"""Candidate terms and direct statement frames for short personal questions.

These are retrieval hints, never facts. Only the original text can be returned,
attributed, scored for answer confidence or learned from. A search term alone
(e.g. 'report' or 'train') does not identify the relation.
"""
from __future__ import annotations

from dataclasses import replace
from functools import cache
import re
from typing import NamedTuple

from mnemosyne._temporal_anchors import anchor_reference_time
from mnemosyne.episodic_facts import (
    _CALENDAR_POINT, _LAST_PERIOD, _MONTH_MAP, _MOVE, _QUANTITY as _AMOUNT, _historical_state_window,
    _strip_temporal_affixes, move_destination,
)
from mnemosyne.text import _TURN_LABEL, _turn_role
from mnemosyne.semantic_memory import _HOUSEHOLD, _NOT_AN_IDENTITY, _PERSON_ROLE


def _original(row, text, owner):
    from mnemosyne.memory_formation import _eligible_user_source

    return row and row.user_id == owner and row.content == text and _eligible_user_source(row)


def _when(row):
    return anchor_reference_time(row.created_at, row.metadata)


def _owned(ops, hits, filt, match):
    from mnemosyne.retrieval import _dialogue_rows

    owner = filt["user_id"]
    pairs = [(h, m) for h in hits if h.kind == "evidence" and h.tenant_id == filt["tenant_id"]
             and h.branch == filt["branch"] and (m := match(h.text))]
    rows = _dialogue_rows(ops, filt["tenant_id"], filt["branch"], (hit.id for hit, _ in pairs))
    for hit, m in pairs:
        row = rows.get(hit.id)
        if _original(row, hit.text, owner):
            yield hit, m, row


class Lookup(NamedTuple):
    terms: str
    statement: re.Pattern
    single: bool = False
    person: bool = False
    relation: str = ""
    history: str = ""
    name_subject: re.Pattern | None = None
    before: str = ""

    def match(self, text):
        head = self.statement.match(text)
        if not head and self.single and (end := _ENDED_ROLE.fullmatch(text)):
            # Bind a reversed denial to this exact relation ("Ann is no longer my boss").
            phrase = end["role"] + " is "
            if (role := self.statement.match(phrase)) and role.end() == len(phrase):
                return end
        if head and _NOT_AN_IDENTITY.fullmatch(text):
            return None
        if head and "move" in head.re.groupindex and head["move"]:
            tail = text[head.end():]
            if not tail[:1].isupper() or not move_destination(tail):
                return None
        # Match tense only in the claim, excluding introductory clauses and names.
        if head and not self.history and _former(head):
            # "I used to work at A but now [I] work at B" contains
            # a current answer only if the same relationship resumes.
            change = _NOW_CLAUSE.search(text, head.end())
            if not change:
                return None
            tail = text[change.end():]
            if not (self.statement.match(tail) or self.statement.match("I " + tail)):
                return None
        return head

    def nonanswers(self, hits, query, direct, ops, filt, anchors):
        """A question, plan or former state can match every word of a current question."""
        if not self.single and (not self.name_subject or re.search(r"\b(?:was|were|did)\b", query, re.I)):
            return set(), set()
        # A one-hit packet can contain only a projection. Check its original
        # source under the same owner even when search did not return the text.
        texts = {h.id: h.text for h in hits if h.kind == "evidence" and h.metadata.get("actor") == "user"}
        projections = {h.id: h.provenance[0] for h in hits if h.kind == "assertion" and len(h.provenance) == 1}
        if missing := set(projections.values()) - texts.keys():
            from mnemosyne.retrieval import _dialogue_rows

            rows = _dialogue_rows(ops, filt["tenant_id"], filt["branch"], missing)
            texts.update((cid, row.content) for cid, row in rows.items()
                         if _original(row, row.content, filt["user_id"]))
        skipped, corrections = set(), set()
        for cid, text in texts.items():
            if len(text) > 256:
                continue
            if self.name_subject:
                # The subject can be a relative's pet or a modifier ("dog trainer").
                # Keep a second introduction in a compound note available to the reader.
                if cid not in direct and not _MULTIPLE_CLAIMS.search(text):
                    if (other := _THIRD_PARTY.match(text)) and not _OWNER_AGAIN.search(text, other.end()):
                        skipped.add(cid)
                    elif ((animal := self.name_subject.search(text)) and _NOT_PET_NAME.fullmatch(text, animal.end())
                          and not _OWNER_AGAIN.search(text, animal.end())):
                        skipped.add(cid)
                continue
            if self.relation == "residence" and not self.history and _MOVED_AWAY.fullmatch(text):
                skipped.add(cid)
            if _POSSIBLE_ROLE.fullmatch(text):
                skipped.add(cid)
            # A coordinated subject is one claim. Apply the same safeguards
            # as for "we" without changing the stored wording or attribution.
            if joint := _JOINT_SUBJECT(text):
                text = "We " + text[joint.end():]
            elif (pair := _OTHER_PAIR(text)) and not _OWNER_AGAIN.search(text, pair.end()):
                skipped.add(cid)
                continue
            if _MULTIPLE_CLAIMS.search(text):
                continue
            if (text.endswith("?") or _UNCONFIRMED.match(text)
                    or (cid not in direct and (other := _THIRD_PARTY.match(text))
                        and not _OWNER_AGAIN.search(text, other.end()))):
                skipped.add(cid)
            elif not self.history:
                head = self.statement.match(text)
                if cid in direct and denial(text):
                    corrections.add(cid)
                elif ((head and _former(head) and not self.match(text))
                        or _NOT_AN_IDENTITY.fullmatch(text) or _ROLE_DETAIL.fullmatch(text)
                        or self.person and not head and _AT_OFFICE.search(text)
                        or "model" in self.statement.groupindex and not head and _OTHER_USE.match(text)
                        or self.relation == "vehicle" and _NOT_VEHICLE.fullmatch(text)
                        or self.relation == "residence" and "city" in query.lower() and head and _not_city(head)):
                    skipped.add(cid)
        if corrections:
            # Ending the latest value does not reinstate an older one. The ranker
            # keeps an unaffected current statement ahead of an unrelated denial.
            if anchors and anchors[0] in corrections:
                end = direct[anchors[0]]
                skipped.update(cid for cid, row in direct.items() if row.trust_tier >= end.trust_tier
                               and _when(row) < _when(end) and not qualified(row.content))
            for hit in hits:
                if any(isinstance(refs := hit.metadata.get(k), (list, tuple)) and not corrections.isdisjoint(refs)
                       for k in ("superseded_by", "earlier_statement_of")):
                    skipped.add(hit.id)
        # A correction belongs in context, but cannot name a replacement.
        excluded = skipped | corrections
        if excluded:
            excluded.update(key for key, source in projections.items() if source in excluded)
            excluded.intersection_update(h.id for h in hits)
        return excluded, excluded - corrections

    def named_answer(self, query, text, update):
        """Only a complete, unqualified statement can establish a synonym."""
        if not self.relation or denial(text) or qualified(text) or not (head := self.match(text)):
            return False
        name = _strip_temporal_affixes(_tail(head)).removesuffix(" now")
        if self.relation == "vehicle":
            return bool(_CAR_NAME.fullmatch(name))
        if not re.fullmatch(_NAME, name) or _NON_NAME.match(name):
            return False
        phrase = head[1].lower()
        if self.relation == "gym":
            member = re.search(r"\bmember(?:ship)?\b", query, re.I)
            if member and not re.search(r"\b(?:member(?:ship)?|joined)\b", phrase):
                return False
            return "gym called" in phrase or "gym named" in phrase or bool(re.fullmatch(_VENUE, name, re.I))
        # An unqualified move can be a change of platforms and a reporting
        # line can name a department. Require evidence of the relation.
        if update and (other := self.match(update)):
            phrase += " " + other[1].lower()
        if self.relation == "residence":
            return bool(re.search(r"\b(?:reside[ds]?|live[ds]?|living)\b", phrase)
                        or phrase.endswith(("home is in ", "home city is ", "share a home in ")) or update and "home" in phrase)
        if self.relation == "manager":
            return bool(re.search(r"\b(?:manager|supervisor|boss)\b", phrase))
        return True

    def prefixes(self):
        """Necessary word prefixes in both SQLite tokens and English search stems."""
        return {
            "residence": ("liv", "resid", "mov", "home"),
            "vehicle": ("car", "vehicl", "driv", "drov"),
            "employer": ("work", "employ", "quit", "resign"),
            "manager": ("manag", "supervisor", "boss", "report"),
            "gym": ("gym", "fit", "athlet", "club", "work", "train", "exercis", "member", "switch"),
        }.get(self.relation, (self.terms,))

    def positions(self, rows, engine, filt):
        """Rank the owner's statements in this access-filtered view, including new arrivals."""
        people = rows._first_person
        cache = vars(rows).setdefault("_owner_rows", {})
        seen, matches, ids = cache.get(self, (0, (), None))
        if ids is not None and seen == len(people):
            return ids

        # Only appends preserve positions. Keep all matches in insertion order:
        # a backfill can change the predecessor even if it is not the latest fact.
        # A literal is necessary for these rules. re.I handles additional
        # Unicode equivalents, so let it decide any non-ASCII case.
        device = "model" in self.statement.groupindex and self.terms.isascii()
        terms = self.prefixes() if self.relation or device else ()
        new = tuple(i for i in (people[seen:] if seen else people) if self._statement(rows[i].text, terms))
        if new or ids is None:
            own = {}
            for i in matches + new:
                row = engine._evidence_row(filt["tenant_id"], filt["branch"], rows[i].id)
                if _original(row, rows[i].text, filt["user_id"]):
                    own[i] = row
            matches, ids = tuple(own), self.ranked(own)
        # Bound even free-form device names. The pipeline still verifies each
        # selected statement with the authoritative reader before serving it.
        if self in cache or (len(cache) < 128 and (ids or "model" not in self.statement.groupindex)):
            cache[self] = len(people), matches, ids
        return ids

    def ranked(self, direct):
        """Put the requested point in the conversation first, before either result limit."""
        if self.history == "previous":
            return self._preceding(direct)
        ids = sorted(direct, key=lambda cid: _when(direct[cid]), reverse=self.history != "first")
        if not self.single or len(ids) < 2:
            return ids
        ids.sort(key=lambda cid: (direct[cid].trust_tier, qualified(direct[cid].content)))
        if not self.history:
            # "I no longer report to Lee" cannot displace "I report to Kim".
            for i, cid in enumerate(ids):
                text = direct[cid].content
                if not denial(text):
                    if i and not any(self.retracts(text, direct[other].content) for other in ids[:i]):
                        ids.insert(0, ids.pop(i))
                    break
            return ids
        # A recent mention of a prior job is not the latest job. A
        # paraphrase of the current job is not a third job, either.
        values = {}
        active = []
        for cid in ids:
            text = direct[cid].content
            head = self.match(text)
            values[cid] = _value(head)
            if not _former(head):
                active.append(values[cid])
        if len(set(active)) == 1:
            for i, cid in enumerate(ids):
                if values[cid] != active[0]:
                    ids.insert(0, ids.pop(i))
                    break
        return ids

    def _preceding(self, direct):
        """Order single-valued claims by their dates, never the order of past-tense mentions."""
        if not self.before and direct:
            # A later departure can establish a former value without naming
            # its replacement. Match the actual object, not just the verb.
            last = max(direct, key=lambda cid: _when(direct[cid]))
            update = direct[last]
            if departed(update.content) or re.search(r"\b(?:no longer|no more|anymore|cancelled|canceled)\b", update.content, re.I):
                previous = (cid for cid, row in direct.items() if _when(row) < _when(update)
                            and row.trust_tier == update.trust_tier and not denial(row.content)
                            and self.retracts(row.content, update.content))
                prior = max(previous, key=lambda cid: _when(direct[cid]), default=None)
                if prior is not None:
                    return [prior, last]
        dated, undated = [], {}
        current = explicit = None
        for cid, row in direct.items():
            text = row.content
            head = self.match(text)
            value = _strip_temporal_affixes(_value(head))
            value = re.sub(r" (?:before|previously|formerly|from \d{4} to \d{4})$", "", value)
            if self.before and value.startswith(self.before + ","):
                return []
            if denial(text) or qualified(text) or not value:
                continue
            start = end = _when(row)
            if _former(head):
                if explicit is None or start > _when(direct[explicit]):
                    explicit = cid
                span = _historical_state_window(text, start)
                if not span or not (span[0] and span[1]):
                    undated[value] = cid
                    continue
                start, end, _ = span
            elif current is None or start > current[0]:
                current = (start, value, cid)
            dated.append((start, end, value, cid))
        if not self.before:
            if current is None:
                return [explicit] if explicit is not None else []
            _, target, active = current
            head = self.match(direct[active].content)
            if head.groupdict().get("move") and "from " in head["move"].casefold():
                return [active]
        else:
            target = self.before
        dated.sort(reverse=True)
        for i, (start, end, value, cid) in enumerate(dated):
            if value != target:
                continue
            # Repeated statements name the same period until a distinct value intervenes.
            if i + 1 < len(dated):
                prior, until, previous, other = dated[i + 1]
                if previous == value:
                    continue
                if prior == start or until > start or (i + 2 < len(dated) and dated[i + 2][1] > prior):
                    return []
            elif start == end and len(undated) == 1:
                previous, other = next(iter(undated.items()))
            else:
                return []
            if not self.before:
                cid = active
            if previous != value and direct[other].trust_tier == direct[cid].trust_tier:
                return [other, cid]
            return []
        return []

    def states_order(self, text):
        """A direct answer can name both values in one source."""
        if len(text) > 256 or self.before not in text.casefold() or _NONFACT.search(text) or denial(text):
            return False
        if marker := re.search(rf"\bbefore {re.escape(self.before)}\b", text, re.I):
            if marker.start() and text[marker.end():].strip(".! "):
                return False
            claim = text[:marker.start()].rstrip() or text[marker.end():].lstrip(", ")
            head = self.match(claim)
            return head and not re.search(r"[.;] ", claim) and _value(head) not in ("", self.before)
        if (head := self.match(text)) and head.groupdict().get("move") and "from " in head["move"].casefold():
            return _value(head) == self.before
        values = {}
        for part in re.split(r",? (?:but|and) |[.;] ", text, maxsplit=1, flags=re.I):
            if not (head := self.match(part)):
                part = "I " + part
                if not (head := self.match(part)):
                    return False
            values[bool(_former(head))] = _value(head)
        return values.get(False) == self.before and values.get(True) not in (None, "", self.before)

    def stated_history(self, hits, ops, filt, direct, anchors):
        """Prefer an explicit move over inferring a predecessor from adjacent statements."""
        latest = max(_owned(ops, hits, filt, self.states_order), key=lambda p: _when(p[2]), default=None)
        if latest and (not anchors or _when(latest[2]) >= _when(direct[anchors[-1]])):
            return [latest[0].id]
        return anchors

    def retracts(self, earlier, later):
        """An explicit denial of the same value can be part of a longer update."""
        if not (head := self.statement.match(earlier)):
            return False
        if vehicle_change(later):
            return True
        if "trade" in head.re.groupindex and (new := self.match(later)) and new["trade"]:
            return True
        value = _value(head)
        if departure := departed(later):
            return self.relation == "employer" and _strip_temporal_affixes(value) == departure["employer"].casefold()
        if other := _ENDED_ROLE.fullmatch(later):
            return bool(self.match(later) and _value(other) == _strip_temporal_affixes(value))
        if ("model" in head.re.groupindex or self.relation == "vehicle") and denial(later) and (other := self.match(later)):
            return _vehicle_or_model(other) == _vehicle_or_model(head)
        if self.relation in {"employer", "manager", "residence"} and not _MULTIPLE_CLAIMS.search(later):
            if (other := self.statement.match(later)) and denial(other[1]):
                target = _strip_temporal_affixes(_value(other).removesuffix(" anymore"))
                return bool(target) and target == _strip_temporal_affixes(value)
        if self.history:
            value = re.sub(r" (?:most|some|every) (?:mornings?|afternoons?|evenings?|days?)$", "", value)
        return len(value) >= 2 and bool(re.search(
            r"\b(?:no longer|no more|do not|don['’]t|used to|left|quit|cancelled|canceled|sold|traded in)\b[^.;]{0,36}?"
            rf"(?<!\w){re.escape(value)}(?!\w)", later.casefold(),
        ))

    def _statement(self, text, terms=()):
        if terms and text.isascii() and not any(map(text.lower().__contains__, terms)):
            return False
        return self.match(text) and not _NONFACT.search(text)

    def verified(self, hits, ops, filt):
        """A public note from someone else cannot speak for the caller."""
        eligible = (hit for _, hit in candidates(hits))
        return {hit.id: row for hit, _, row in _owned(ops, eligible, filt, self._statement)}


_NON_NAME = re.compile(
    r"(?:here|there|nowhere|nobody|nothing|none|no|someone|them|him|her|us|myself|themselves|"
    r"christmas|easter|night|noon|midnight|present|last|next)\b", re.I,
)
_NONFACT = re.compile(
    r"""[?"“”\n]|\b(?:if|might|maybe|probably|suppose|imagine|would|could|should|plan to|want|example|quote|said|asked)\b""", re.I,
)
_QUALIFIED = re.compile(
    r"\b(?:weekends?|weekdays?|(?:mon|tues|wednes|thurs|fri|satur|sun)days?|evenings?|mornings?|"
    r"part.time|temporar\w*|only|sometimes|unless|during|until|also|additionally|second|another)\b", re.I,
)
_LEAD = (r"^(?:(?:after|since|following) [\w -]{1,42},? |(?:now|currently|these days|actually),? "
         r"|(?:i|we) [\w -]{1,60}, (?:so |and )?"
         r"|(?:[\w-]+ )?(?:update|news|correction): )?")
_SELF = (r"(?:i|we)(?:['’](?:m|ve|re)| (?:am|are|was|were|have))? "
         r"(?:(?:now|currently|previously|formerly|(?:once|last)(?= (?:lived|worked|resided|reported) )|used to(?: be)?) )?")
_JOINT_SUBJECT = re.compile(_HOUSEHOLD, re.I).match
shared_statement = re.compile(_HOUSEHOLD + r"(?=(?:live|reside) in |work (?:for|at) )", re.I).match
_OTHER_PAIR = re.compile(
    rf"(?:my|our) (?:{_PERSON_ROLE}) and (?:my|our) (?:{_PERSON_ROLE}) (?:both )?(?:live|reside|work) ", re.I,
).match
_MINE = r"(?:my|our) (?:(?:new|current|former|previous) )?"
_IS = r" (?:is|was|used to be) "
_PERSON_IS = r"(?:['’]s (?:first |full )?name)?" + _IS
_MULTIPLE_CLAIMS = re.compile(r"[.;!?]\s|(?:,| and) (?:i|we|my|our|now|joined|moved|switched)\b|\b(?:but|then)\b", re.I)
# A past participle with an open duration can describe a state still in force.
ongoing = re.compile(
    r"(?:['’]ve| have) (?:lived|resided|worked|reported|been (?:working|living)) [^.;!?]{1,72}?"
    rf"(?P<duration> (?:since (?:{_CALENDAR_POINT}|{_LAST_PERIOD}|(?:last )?(?:{'|'.join(_MONTH_MAP)}))"
    rf"|for (?:(?:about|over|almost|approximately) )?(?:a|an|\d+|{_AMOUNT}) (?:days?|weeks?|months?|years?)))\s*[.!]?$", re.I,
).search
_MOVED_AWAY = re.compile(
    _SELF + r"(?:lived|resided) [^.;!?]+?,? (?:but|and|then) (?:(?:i|we) )?"
    r"(?:have )?(?:since )?moved (?:out|away)[.!]?", re.I,
)
_ADDRESS = re.compile(
    r"(?:\d+ [\w -]+(?:street|road|avenue|lane|way|drive|blvd|st|rd|ave)|[\w -]+ (?:hotel|motel|hostel))", re.I,
)
_UNCONFIRMED = re.compile(
    r"(?:i|we)(?:['’]ll| (?:will|won['’]t|might|may|could|would|should|plan to|want to|hope to|think|wonder|thought)"
    r"|(?:['’](?:m|re)| am| are) (?:going to|planning to|considering|not sure))\b", re.I,
)
_AT_OFFICE = re.compile(r" at (?:my|our) [\w-]+['’]s (?:office|practice|clinic)[.!]?$", re.I)
_ROLE_DETAIL = re.compile(
    _MINE + r"(?:own )?(?:boss|supervisor|manager) (?:is an? (?:new )?(?-i:[a-z-]+)"
    r"|(?:asked|will|met with|went to|reports to|has been on|was (?-i:[a-z]+ing)) [^.!?;]+)[.!]?", re.I,
)
_FORMER = re.compile(r"\b(?:was|were|previous(?:ly)?|former(?:ly)?|used to|reported|worked|lived|resided|drove)\b", re.I)
_PRESENT = re.compile(r"^(?:now|currently) |,? (?:now|currently)$")
_NOW_CLAUSE = re.compile(r"(?:[,;.]| (?:but|and)) (?:i |we )?(?:now|currently|these days) ", re.I)
_NEGATION = r"(?:(?:no longer|do not|(?<=have )not|haven['’]t|don['’]t) )?"
_NAME = r"[A-Z][\w'’-]+(?: [A-Z][\w'’-]+){0,2}"
_ENDED_ROLE = re.compile(rf"((?P<name>{_NAME}) (?i:is no longer (?P<role>(?:my|our) [\w -]+)))[.!]?")
_POSSIBLE_ROLE = re.compile(rf"(?:(?:Mr|Ms|Mrs|Dr)\. )?{_NAME} (?i:(?:might|may|could|will) (?:be|become) (?:my|our) [\w -]+)[.!]?")
_THIRD_PARTY = re.compile(
    _LEAD + _MINE + rf"(?:(?:older|younger|best|second|project) )?"
    rf"(?:{_PERSON_ROLE}|intern|housemate|supervisor|dentist|physician|doctor|vet|optometrist)"
    r"(?:['’]s\b| (?:still )?(?:lives|resides|works|drives|trains|reports|uses|has|goes|joined)\b)", re.I,
)
_OWNER_AGAIN = re.compile(
    rf"\b(?:i|me|we|us)\b|\b(?:my|our) (?!(?:{_PERSON_ROLE})\b)|\b(?:is|was|also) (?:now )?(?:my|our) ", re.I,
)
_LEAVE = (r"(?:i|we)(?:['’]ve| have)? (?:just )?(?:quit (?:(?:my job|working) (?:at|for) )?|resigned from )"
          rf"(?=(?P<employer>(?-i:{_NAME}))(?: yesterday)?[.!]?$)")
departed = re.compile(_LEAD + _LEAVE, re.I).match
_GYM = r"(?:gym|fitness|athletic(?:s| club)?|health club|sports club)"
_VENUE = rf"(?:(?-i:{_NAME}) {_GYM}|{_GYM} (?-i:{_NAME}))"
_CLUB = rf"(?:{_VENUE}|(?-i:{_NAME}) (?:club|studio))"
_FACILITY = r"(?:the |an? )?(?:[\w-]+ ){0,2}(?:wall|gym|track|pool|rink|courts?|studio|field|arena)"
_SWITCH = rf"no more {_CLUB} for (?:me|us), "
_CANCEL = rf"cancell?ed (?:my|our) (?:{_VENUE}|gym) membership[.!]?$"
_DENIAL = re.compile(rf"\b(?:(?:no longer|do not|have not|haven['’]t|don['’]t)\b|{_CANCEL})", re.I)
_QUANTITY = re.compile(
    r"\b(?:the|my|our) ([\w-]+(?: [\w-]+){0,4}?) (?:is|was|at|to|(?:went|has gone) (?:up|down) to)"
    r" (?:now )?[$£€]?\d+(?![\d:/-])", re.I,
)
_SALE = (r"(?:(?:i|we) )?(?:sold|traded in) (?:my|our|the) (?:old |previous )?(?:car|vehicle)"
         r"(?: yesterday| (?:last|this) (?:week|month|year))?[.,;] (?:(?:these days|now|currently),? )?")
_MODEL = r"(?-i:(?:[A-Z][\w+’-]+|[a-z]+[A-Z0-9][\w+’-]*)(?: [A-Z0-9][\w+’-]*){0,3})"
_CAR_NAME = re.compile(
    rf"(?:an? |the )(?:{_MODEL}|(?:\w+ ){{0,2}}(?:coupe|sedan|truck|van|pickup|suv|hatchback|convertible))", re.I,
)
_NOT_VEHICLE = re.compile(
    _MINE + r"(?:car|vehicle)" + _IS + r"(?:an? )?(?:total loss|write[ -]?off|wreck)[.!]?|"
    + _SELF + rf"drive (?:an? |my )?(?:{_PERSON_ROLE}|passenger) (?:to|from|into) .+", re.I,
)
_OTHER_USE = re.compile(_SELF + rf"use (?:an? |the )?{_MODEL} as (?:my|our) [\w -]+[.!]?$", re.I)
_VEHICLE = rf"(?:an? |the |my )(?!(?:{_PERSON_ROLE}|passenger)(?:[.!]?$| (?:to|from|into|home)\b))"
_NEW_CAR = _SALE + _SELF + r"(?:drive|driving|get around in) " + _VEHICLE
# A sale counts only with an explicit new vehicle in the same statement.
vehicle_change = re.compile(_LEAD + _NEW_CAR, re.I).match
_FIRST_PERSON = re.compile(
    # Existence only. Try a direct subject before consuming the optional lead.
    _LEAD + "?" + rf"(?:(?:my|our|i|we|home)\b|(?-i:{_NAME})(?:, | is no longer )(?:my|our) |(?:{_SALE}|{_SWITCH})(?:i|we)\b)", re.I,
)
_OTHER_SUBJECT = re.compile(
    rf"(?i:{_LEAD})((?i:{_MINE}(?:(?:older|younger|eldest|youngest|pet) )?(?:{_PERSON_ROLE})\b)"
    r"(?: [A-Z][\w'’-]+)?|(?i:he|she|they|his|her|their)\b|[A-Z][\w-]+['’]s\b)"
)
# A person's whereabouts or activity doesn't identify a replacement.
_IDENTITY = (r"(?!(?:(?:now|currently) )?(?:on|at|in|away|off|out|back|from|not|still|"
             r"unavailable|(?-i:[a-z]{2,}ing))\b)(?:(?:called|named) )?")


def _not_city(head):
    phrase = head[1].lower()
    if phrase.endswith(("near ", "close to ")):
        return True
    value = _strip_temporal_affixes(_tail(head))
    return (phrase.endswith("at ") and _ADDRESS.fullmatch(value)
            or "home" in phrase and value.lower().startswith(("near ", "close to ")))


def _former(head):
    return _FORMER.search(head[1]) and not (ongoing(head.string) or denial(head[1]))


def _tail(head):
    span = ongoing(head.string)
    return head.string[head.end():span.start("duration") if span else None]



def _vehicle_or_model(head):
    return re.sub(r"^(?:an?|the|my|our) ", "", _strip_temporal_affixes(_value(head)).removesuffix(" anymore"))


def _value(head):
    if head.re is _ENDED_ROLE:
        return head["name"].casefold()
    if "model" in head.re.groupindex:
        return head["model"].casefold()
    return _PRESENT.sub("", _tail(head).strip(" .!").casefold())


def qualified(text):
    # A time limit on a former job does not qualify the new one.
    transition = _NOW_CLAUSE.search(text)
    return bool(_QUALIFIED.search(text, transition.end() if transition else 0)
                or re.search(r"\bdriv(?:e|ing)\b[^.;]{0,48}\bfor work\b", text, re.I))


def denial(text):
    return bool(departed(text) or _DENIAL.search(text) and not _NOW_CLAUSE.search(text))


def schedule_statement(query):
    """Use identical event names and time qualifiers in search and prompt selection."""
    question = re.fullmatch(
        r"(?:when|what time) is (?:(?:my|the|our) )?([\w-]+(?: [\w-]+){0,4})\??", query.strip(), re.I,
    )
    if question:
        return re.compile(
            rf"(?:(?:my|the|our) )?{re.escape(question[1])} (?:is (?:now )?at|moved to|(?:now )?starts at) "
            r"(?:[01]?\d|2[0-3]):[0-5]\d(?: ?[ap]m)?( on \w+(?: and \w+days?)?)?\.?", re.I,
        )


def statements(text):
    """A transcript can contain another speaker's update or question."""
    text = text.strip()
    lines = (text,)
    if ":" in text and _TURN_LABEL.match(text):
        turns = [_TURN_LABEL.match(line.lstrip()) for line in text.splitlines() if line.strip()]
        if not all(turns):  # Ambiguous continuation of the preceding speaker.
            return
        lines = (m.string[m.end():] for m in turns if _turn_role(m) in ("user", "human"))
    for line in lines:
        if _NONFACT.search(line):
            continue
        who, amount = _OTHER_SUBJECT.match(line), _QUANTITY.search(line)
        yield line, (who[1].casefold().replace("’", "'") if who else "", amount[1].casefold() if amount else "")


def candidates(hits, start=0):
    first = _FIRST_PERSON.match
    for i, hit in enumerate(hits, start):
        if (hit.kind == "evidence" and len(hit.text) <= 256 and hit.trust_tier in (0, 1)
                and hit.metadata.get("actor") == "user" and first(hit.text)):
            yield i, hit


def event_answers(ops, hits, filt, query):
    """Prefer the requested detail to a denial. Respect a later withdrawal of that exact detail."""
    if len(hits) < 2 or not re.match(r"\s*(?:where|when)\s+did\s+i\b", query, re.I):
        return {}, {}
    from mnemosyne.retrieval import _QUERY_WORD_RE, _dialogue_rows, _event_account, _event_detail

    ask = _QUERY_WORD_RE.findall(query.lower().replace("’", "'"))
    if len(ask) < 5:
        return {}, {}
    candidates, indirect = {}, set()
    for hit in hits:
        if (hit.kind != "evidence" or hit.tenant_id != filt["tenant_id"] or hit.branch != filt["branch"]
                or len(hit.text) > 256 or hit.metadata.get("required")):
            continue
        if (hit.metadata.get("actor") != "user" or hit.trust_tier not in (0, 1)
                or not (account := _event_account(hit.text))):
            indirect.add(hit.id)
            continue
        detail = _event_detail(ask, 3, *account)
        if detail is not None:
            # A bare topic question can precede a declarative answer or denial.
            # Keep the normal exclusions for quotes, questions and hypotheticals.
            text = hit.text
            if detail and "?" in text and text.partition("?")[0].lower().split() == ask[4:]:
                text = text.replace("?", "", 1)
            candidates[hit.id] = (hit.text, detail if not _NONFACT.search(text) else False)

    # Avoid another store read unless there is an actual choice.
    if len(candidates) + len(indirect) < 2 or not any(d and not d.denied for _, d in candidates.values()):
        return {}, {}
    rows = _dialogue_rows(ops, filt["tenant_id"], filt["branch"], candidates)
    facts, misses, denials = {}, {}, {}
    for cid, (text, detail) in candidates.items():
        row = rows.get(cid)
        if not _original(row, text, filt["user_id"]):
            indirect.add(cid)
            continue
        when = _when(row)
        if detail and not detail.denied:
            facts[cid] = (when, row.trust_tier, detail.value)
            continue
        denied = detail.value if detail else None
        misses[cid] = (when, row.trust_tier, denied)
        if detail:
            for tier in range(row.trust_tier, 2):
                key = (denied, tier)
                if key not in denials or when > denials[key][0]:
                    denials[key] = (when, cid)

    # "I never left the lab" covers any time. A denial limited to
    # Tuesday cannot withdraw the statement about Friday.
    withdrawn = {}
    for cid, (when, tier, detail) in facts.items():
        latest = max(denials.get((key, tier), (when, "")) for key in (detail, ()))
        if latest[0] > when:
            withdrawn[cid] = latest[1]
    prefer = withdrawn.copy()
    active = facts.keys() - withdrawn.keys()
    if len(active) == 1:
        fact, = active
        when, tier, detail = facts[fact]
        prefer.update(dict.fromkeys(indirect, fact))
        for cid, (other_time, trust, denied) in misses.items():
            if tier < trust or tier == trust and (when > other_time or denied and denied != detail):
                prefer[cid] = fact
        for cid in withdrawn:
            if tier <= facts[cid][1] and when > facts[cid][0]:
                prefer[cid] = fact
    return prefer, withdrawn


# Question focus, lexical probes, and the constructions that can actually answer it.
_PROVIDERS = (
    ("vet|veterinarian", "veterinary care"),
    ("doctor|physician", "primary care"),
    ("dentist", "dental care"),
    ("optometrist", "eye care"),
    ("insurer", "insurance provider"),
)
_LOOKUPS = [
    *((rf"(?:{role})(?: called| named)?", role.replace("|", " ") + " " + field.split()[0],
       _MINE + rf"(?:{role}|{field})" + _PERSON_IS + _IDENTITY + "|" +
       _SELF + rf"(?:changed|moved|switched|transferred) (?:my |our )?(?:{role}|{field}) to ", True, True)
      for role, field in _PROVIDERS),
    (r"(?:manager|supervisor|boss)(?: called| named)?|report to|supervises", "manager boss supervisor report reported",
     _MINE + r"(?:manager|boss|supervisor)(?: at work)?" + _PERSON_IS + _IDENTITY + "|" +
     _SELF + _NEGATION + r"report(?:ed)? to (?!(?:work|duty|(?:the|our|my) (?:[\w-]+ )?(?:office|building|site))\b)", True, True, "manager"),
    (r"(?:city )?(?:live|reside)(?: in)?|home(?: city)?|residence", "live lived living reside resided home moved",
     _HOUSEHOLD + _NEGATION + r"(?:live|reside|share a home) in |"
     + _SELF + _NEGATION + rf"(?:(?:lived?|resided?|(?:been )?living) (?:in|at|near|close to) |(?P<move>{_MOVE}))|" + _MINE + "home(?: city)?" + _IS + "(?:in )?|"
     r"home for me is |(?:I|We) [\w -]{1,40} (?:the )?move,? (?:my |our )?home is ", True, False, "residence"),
    (r"employer|employs|work(?: for| at)?|employed(?: by| at)?|workplace", "work worked employed employer workplace quit resigned",
     _HOUSEHOLD + _NEGATION + r"work (?:at|for) (?!home[.!]?$)|"
     + _SELF + _NEGATION + r"(?:work(?:ing|ed)? (?:at|for)|been working (?:at|for)|employed (?:at|by)) (?!home[.!]?$)|"
     + _LEAVE + "|" + _SELF + r"(?:left|quit) [\w &-]+ and (?:now )?work (?:at|for) |" + _MINE + r"(?:employer|workplace)" + _IS, True, False, "employer"),
    (r"occupation|profession|job|for a living", "job occupation profession work",
     _SELF + r"work(?:ing)? as |" + _MINE + r"(?:occupation|job|profession) is "),
    (r"get to work|commute(?: to work)?|travel to work", "commute work office",
     _SELF + r"(?:commute|(?:ride|take|cycle|walk|drive|bike|catch|travel)\b[^.;!]{0,48}\b(?:to|into) (?:work|the office))"),
    (r"(?:languages? )?(?:speak|fluent in)|native language", "language speak fluent bilingual",
     _SELF + r"(?:speak (?!at |to |with |for |on |about )|fluent in |bilingual\b)|" + _MINE + r"(?:native|first) language is "),
    (r"gym(?: go to| a member of| membership)?|work out|exercise", "gym membership workout workouts fitness exercise",
     _MINE + r"gym(?: is | was | membership is (?:with|at) )|" + _SELF + _NEGATION +
     rf"(?:go to (?:the )?gym\b|work out at |exercise at |train at |switched gyms? to |{_CANCEL}"
     rf"|switched to {_FACILITY} at (?=(?-i:{_NAME}) for (?:my|our) workouts?[.!]?$)"
     rf"|joined (?:a |the )?gym (?:named|called) "
     rf"|(?:a membership (?:at|with)|a member of|joined|switched to) (?={_VENUE}[.!]?$))|"
     # A studio or club alone could be unrelated. Require a gym on at least one side.
     rf"(?=[^.!;]{{0,105}}\b{_GYM}\b)(?:{_SWITCH}{_SELF}switched to |{_SELF}switched from {_CLUB} to |"
     rf"{_SELF}cancell?ed (?:my|our) {_CLUB} membership and joined )(?={_CLUB}(?: instead)?[.!]?$)", True, False, "gym"),
    (r"(?:car|vehicle)(?: drive)?|drive", "car vehicle drive driving",
     _MINE + r"(?:car|vehicle)" + _IS + "|" + _SELF + _NEGATION + r"(?:drive|driving|drove) " + _VEHICLE + "|" + _NEW_CAR, True, False, "vehicle"),
    (r"pharmacy(?: use)?|fill (?:my )?prescriptions", "pharmacy prescriptions",
     _MINE + r"pharmacy is |" + _SELF + r"(?:fill (?:my |our )?prescriptions at|use [\w -]{1,50} pharmacy) ", True),
    (r"(?:internet|broadband) (?:provider|service)|provider use for internet", "internet broadband isp",
     _MINE + r"(?:(?:internet|broadband)(?: provider)?|isp) is ", True),
    (r"(?:drug |food )?allergies|allergic to", "allergy allergies allergic",
     _SELF + r"(?:allergic to |an allergy to |allergies to )|" + _MINE + r"(?:\w+ )?allergies\b"),
    (r"(?:wedding )?anniversary|(?:get )?married|wedding(?: date)?", "married anniversary wedding",
     _SELF + r"(?:got )?married\b|" + _MINE + r"wedding\b"),
    (r"diet(?: follow)?|dietary (?:needs|restrictions)|(?:should )?avoid eating",
     "diet allergy allergic vegan vegetarian pescatarian intolerant gluten",
     _SELF + r"(?:an? )?(?:allergic to |vegan|vegetarian|pescatarian|lactose intolerant|gluten[ -]free)\b|"
     + _MINE + r"(?:diet|food allergies)\b"),
]
_RULES = [(re.compile(q), Lookup(terms, re.compile(_LEAD + "(" + claim + ")", re.I), *flags))
          for q, terms, claim, *flags in _LOOKUPS]
_QUESTION = re.compile(r"^(?:what|who|whom|where|which|when|how|any)\b", re.I)
_FILLER = re.compile(
    r"\b(?:what|who|whom|where|which|when|how|any)(?:['’]s)?\b|\b(?:my|our|do|did|does|i|we|me|is|are|am|was|were|"
    r"have|current|now|currently)\b",
)
_PAST = re.compile(r"\b(?:(first|earliest|original(?:ly)?|initially)|before|previous(?:ly)?|former(?:ly)?|earlier|"
                   r"prior|used? to(?: be)?)\b")


_NOT_PET_NAME = re.compile(
    rf" (?:(?:was|used to be) (?:named|called) {_NAME}[.!]?|is (?:named|called) (?:{_NAME}\?|an? [a-z]+[.!]?)"
    r"|(?:trainer|walker|sitter|groomer|vet|food|bed|toy) (?:is|was|comes|came) [^,;.!?]+[.!]?)",
)


@cache
def _pet_name(terms):
    """Compile once per species in the fixed vocabulary. Never cache a user's question."""
    animal = "(?:" + terms.replace(" ", "|") + ")"
    name = rf"(?-i:{_NAME})"
    intro = (
        rf"(?!(?:today|yesterday|tomorrow|recently|well|hey|actually|now|finally|yes|no),){name}, {_MINE}{animal}(?=,|[.!]?$)"
        rf"|{_MINE}{animal}(?:, | (?:is )?(?:called |named )?|['’]s name is ){name}"
        rf"|{_SELF}(?:have|adopted|got) an? {animal} (?:named|called) {name}"
    )
    return Lookup(terms, re.compile(_LEAD + "(" + intro + ")", re.I),
                  name_subject=re.compile(rf"\b(?:{_MINE}|(?:an?|the) ){animal}\b", re.I))


def _device(item):
    """Bind the named product to the requested use, never just a mention or a repair."""
    noun = re.escape(item)
    owned = rf"(?:my|our) (?:(?:old|{_MODEL}) )?{noun}"
    claim = (
        rf"(?:my|our) (?:{_PERSON_ROLE})['’]s (?:old )?{noun} is now (?:my|our) {noun}, |"
        rf"{_MINE}{noun}{_IS}(?:now )?|{_SELF}(?:replaced {owned} with |(?P<trade>traded in) {owned} and (?:now )?use "
        rf"|switched {noun}s?(?: to |[,.;] it(?:['’]s| is) )"
        rf"|(?:{_NEGATION}use |replaced {_MODEL} with )(?=[^.!;]+ as (?:my|our) {noun}\b))"
    )
    value = rf"(?:an? |the )?(?P<model>{_MODEL})(?: as (?:my|our) {noun})?(?: now)?[.!]?$"
    return Lookup(item, re.compile(_LEAD + "(" + claim + ")" + value, re.I), single=True)


def repeated_value(text, lookup=None, earlier=None):
    """Match only a single, direct, unqualified current value on a duplicate capture."""
    if (len(text) > 256 or not _FIRST_PERSON.match(text) or _NONFACT.search(text)
            or _MULTIPLE_CLAIMS.search(text) or qualified(text)):
        return None
    for rule in (lookup,) if lookup else _RECURRING:
        if head := rule.match(text):
            if denial(text):
                return (rule, None) if earlier and rule.retracts(earlier, text) else None
            value = _strip_temporal_affixes(_value(head))
            if value and not _NON_NAME.match(value) and not _ROLE_DETAIL.fullmatch(text):
                return rule, value
    return None


_RECURRING = [rule for _, rule in _RULES if rule.relation and rule.relation != "vehicle"] + [_device(k) for k in ("phone", "laptop", "tablet")]


def personal_lookup(query: str) -> Lookup | None:
    if len(query) > 100 or not _QUESTION.match(query):
        return None
    q = query.casefold().strip().rstrip("?")
    if not re.search(r"\b(?:my|our|i|me|we)\b", q):
        return None
    past = _PAST.search(q)
    boundary = re.search(rf" (?i:before) ({_NAME})\??$", query.strip()) if past else None
    if boundary:
        q = q.removesuffix(boundary[1].casefold())
    focus = " ".join(_FILLER.sub("", _PAST.sub("", q)).split())
    if q.startswith("when ") and not re.search(r"\b(?:married|anniversary|wedding)\b", focus):
        return None
    if not past and (pet := re.fullmatch(r"(\w+)(?:['’]s name| named| called)", focus)):
        from mnemosyne.premise_verifier import _ANIMAL_TERMS

        if terms := _ANIMAL_TERMS.get(pet[1]):
            return _pet_name(terms)
    for pattern, lookup in _RULES:
        if pattern.fullmatch(focus):
            break
    else:
        product = re.fullmatch(r"([\w-]+(?: [\w-]+){0,2}) use", focus)
        if not product or product[1].endswith("s") or not q.startswith(("what ", "which ")):
            return None
        lookup = _device(product[1])
    if boundary:
        return lookup._replace(history="previous", before=boundary[1].casefold()) if lookup.single else None
    if lookup.single and (past or re.search(r"\b(?:was|were)\b", q)):
        return lookup._replace(history="first" if past and past[1] else "previous")
    return lookup


_ROLE = r"(?:my|our) (?:(?:current|previous|former) )?([\w-]+)"
_ROLE_QUESTION = re.compile(rf"(?:who|what)(?:['’]s| is| was) {_ROLE}(?: called| named)?\??", re.I)
_ROLE_LOCATION = re.compile(
    rf"(?:where|(?:which|what) (?:city|town|country|state)) (?:does|is|did|was) {_ROLE} "
    r"(live|work|reside|study|teach|stay|based)(?: (?:in|at))?\??", re.I,
)


def named_property(ops, hits, filt, q):
    """Keep the two original statements behind an item's name or stated kind and its property."""
    from mnemosyne.retrieval import _COLOR_FIELDS, _FIELD_KIND, _physical_value, _property_source

    if len(hits) < 2 or len(q.string) > 120 or _PAST.search(q.string):
        return []
    subject = re.sub(r"^(?:my|our) ", "", q["rest"])
    if not re.fullmatch(r"[\w’'-]+(?: [\w-]+){0,2}", subject):
        return []
    field = q["attr"]
    request = re.fullmatch(
        rf"(?:what|which) (?:(?:{field} is|is the {field} of) (my|our) {subject}"
        rf"|{field} of {subject} do (i|we) (?:currently )?(?:use|wear|drive|ride|drink|buy))[?.!]*", q.string,
    )
    if not request:
        return []
    owner = request[1] or ("my" if request[2] == "i" else "our")
    label = re.compile(rf"(?i:{owner} {subject} is (?:called|named) )({_NAME})\.?")
    for _, item in candidates(hits):
        if named := label.fullmatch(item.text):
            word = named[1]
            prefix = rf"(?i:the )(?:{word} {field}|{field} of {word})"
            break
        # A kind is a weaker link than a unique name. Do not transfer it
        # from a different owner, an accessory or a qualified description.
        text = item.text.lower()
        if (text.startswith(owner + " ") and (kind := _FIELD_KIND.fullmatch(text))
                and kind[1] == subject and re.fullmatch(r"[\w -]+", subject)
                and not _QUALIFIED.search(text) and not _PAST.search(text)):
            word = kind[2]
            prefix = rf"(?i:(?:the|{owner}) {word} {field}|the {field} of (?:{owner} )?{word})"
            break
    else:
        return []
    if _NON_NAME.match(word):
        return []
    shape = r"[a-z]+(?: [a-z]+)?" if field in _COLOR_FIELDS else _MODEL
    detail = re.compile(rf"{prefix} is ({shape})\.?")
    if not any(h.kind == "evidence" and detail.fullmatch(h.text) for h in hits):
        return []
    # A conflicting label can share just the nickname, outside the question's shortlist.
    terms = f"{word} {subject}"
    nearby = ops.lexical_search(terms if named else f"{terms} {word}s {subject}s", 16, filt)
    if len(nearby) >= 16:
        return []
    related = re.compile(rf"\b(?:{word}|{subject})(?:es|s)?\b", re.I)
    distinct = {h.id: h for h in (*nearby, *hits) if h.kind == "evidence"}
    pair = list(_owned(ops, distinct.values(), filt, related.search))
    if len(pair) != 2 or any(
        not _property_source(h) or _NONFACT.search(h.text)
        or any(row.metadata.get(key) for key in ("shared_turn", "contested", "superseded_by"))
        for h, _, row in pair
    ):
        return []
    (first, _, old), (last, _, new) = sorted(pair, key=lambda entry: _when(entry[2]))
    value = detail.fullmatch(last.text)
    if (first.id != item.id or not value or _NON_NAME.match(value[1])
            or re.match(r"(?:Not|Unknown|Unsure|TBD|None|Unclear|Uncertain)\b", value[1], re.I)
            or field in _COLOR_FIELDS and _physical_value(field, value[1]) is not True
            or _when(new) <= _when(old) or last.trust_tier > first.trust_tier):
        return []
    return [last.id, first.id]


def role_evidence(ops, hits, filt, query):
    """Follow a change of person and, for a location, two independent facts.

    Require both complete, unambiguous pairs. A city is still true of the
    former contact, so only the name is tagged as a restatement.
    """
    q = _ROLE_LOCATION.fullmatch(query.strip()) or _ROLE_QUESTION.fullmatch(query.strip())
    if len(hits) < 2 or not q:
        return None
    role = re.escape(q[1].lower())
    intro = re.compile(
        rf"(?i:(?:my|our) (new )?{role} is (now )?|(?:i|we) have a (new )?{role}(?: now)?,? it['’]s )({_NAME})\.?"
    )
    roles = []
    for hit, match, source in _owned(ops, hits, filt, intro.fullmatch):
        if hit.metadata.get("contested"):
            return None
        roles.append((_when(source), any(match.groups()[:-1]), match[4], hit))
    if len(roles) != 2:
        return None
    (a, _, old, first), (b, change, new, last) = sorted(roles, key=lambda row: row[0])
    if not change or a == b or old == new or last.trust_tier > first.trust_tier:
        return None
    if q.re == _ROLE_QUESTION:
        return last, first
    verb = q[2].lower()
    predicate = {"based": "is based", "study": "studies", "teach": "teaches"}.get(verb, verb + "s")
    detail = re.compile(rf"({_NAME}) {predicate} (?:in|at|near) {_NAME}\.?")
    # Limit the second hop to the native lexical index, under the same access
    # filter. Do not send names to an external vector service or fetch a corpus.
    places = {}
    nearby = ops.lexical_search(f"{old} {new}", 16, filt)
    for hit, m, _ in _owned(ops, nearby, filt, detail.fullmatch):
        if m[1] not in (old, new):
            continue
        if m[1] in places or hit.metadata.get("contested") or hit.metadata.get("superseded_by"):
            return None
        places[m[1]] = hit
    if len(places) != 2:
        return None
    before, after = places[old], places[new]
    if after.trust_tier > before.trust_tier:
        return None
    return last, after, first, before


def rank_role(hits, roles, limit, query):
    selected = [h.id for h in roles]
    found = {h.id: h for h in hits if h.kind == "evidence" and h.id in selected}
    if len(found) != len(selected) or any(h.metadata.get("contested") for h in found.values()):
        return hits
    last, first = found[selected[0]], found[selected[len(selected) // 2]]
    if (last.metadata.get("superseded_by") or first.metadata.get("superseded_by", [last.id]) != [last.id]
            or last.metadata.get("supersedes", first.id) != first.id):
        return hits
    past = bool(_PAST.search(query.casefold()))
    pair = [first if past else replace(last, metadata={**last.metadata, "later_statement_of": [first.id]})]
    if len(selected) == 4:
        after, before = found[selected[1]], found[selected[3]]
        if after.metadata.get("superseded_by") or before.metadata.get("superseded_by"):
            return hits
        if not past:
            pair[0].metadata["role_detail"] = after.id
        pair.append(before if past else replace(after, metadata={
            **after.metadata, "role_subject": last.id, "other_subject_detail": before.id,
        }))
    if limit == 1:
        pair.reverse()  # The location itself names its subject.
    ranks = [i for i, h in enumerate(hits) if h.id in selected or (
        h.kind == "assertion" and len(h.provenance) == 1 and h.provenance[0] in selected)]
    occupants = [hits[i] for i in ranks]
    preferred = {h.id for h in pair}
    rest = [h for h in occupants if h.id not in preferred]
    rest.sort(key=lambda h: preferred.isdisjoint(h.provenance))
    pair.extend(replace(h, metadata={**h.metadata, "earlier_statement_of": [last.id]}) if h.id == first.id else h
                for h in rest)
    # Preserve the available score distribution and each hit's raw model signals.
    result = hits.copy()
    for i, hit, score in zip(ranks, pair, sorted((h.score for h in occupants), reverse=True), strict=True):
        result[i] = replace(hit, score=score)
    return result
