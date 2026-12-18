"""Form owned semantic memory from direct, current user statements."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from itertools import count
from types import MappingProxyType
from uuid import NAMESPACE_URL, uuid5

from mnemosyne._callables import accepts_keywords
from mnemosyne.access_policy import evidence_expiry_deadline, merge_access_policies
from mnemosyne.episodic_facts import ExtractedFacts, extract_episodic_facts, _strip_temporal_affixes, _to_utc
from mnemosyne.assertion_semantics import assertion_object_key, assertion_predicate_key
from mnemosyne._temporal_anchors import _SENTENCE_BREAK, anchor_reference_time
from mnemosyne.event_ledger import _QUOTATION
from mnemosyne.models import DIRECT_SOURCE_TYPES, utc_now
from mnemosyne.retrieval import _evidence_sources_readable, _native_evidence_reader, derived_source_cids
from mnemosyne.security import is_write_tainted
from mnemosyne.semantic_memory import (
    SemanticProjection, SourceSpan, build_semantic_projection, semantic_metadata, source_spans, _NOT_AN_IDENTITY,
    expand_contractions, is_owned_entity_clause, readable_prior_assertions, self_contained_states, _PERSON_ROLE, _REFERENCE,
)
from mnemosyne.commitment_memory import (
    _apply_commitment_changes, _CommitmentPreview, commitment_changes,
)
from mnemosyne.entity_context import focus_turn, source_entity_scope


_FIRST_PERSON = re.compile(r"^(?:I\b|I['’](?:m|ve|ll|d)\b|We\b|We['’](?:re|ve|ll|d)\b|My\b|Our\b)", re.I)
# Stripped only before a first-person word, so "No dogs are allowed" and "No I/O errors" keep their meaning;
# "update"/"correction" need punctuation because "Update my address" is an instruction, not a lead.
_DISCOURSE_LEAD = re.compile(
    r"^(?:(?:actually|no|sorry|well|so|also|oh|yes|fyi|btw|by the way)\b[,:!\s]*|(?:correction|update)\s*[,:!]\s*)+"
    r"(?=(?:I|We|My|Our)(?:\s|['’]))", re.I,
)
# Closed-list time/stance leads, likewise only before a first-person word. A
# dated lead is kept for the extractor; a present/stance lead is dropped.
_CLAUSE_LEAD = re.compile(
    r"^(?:(?:right now|now|currently|these days|nowadays|at the moment|at present|presently|recently|lately|"
    r"honestly|frankly|personally|for the record|for context|just so you know|heads up|quick note|side note)"
    r"|(?P<dated>today|yesterday|(?:last|this|earlier this)\s+(?:week|weekend|month|year|spring|summer|fall|autumn|winter)"
    r"|(?:as of|since)(?:\s+(?!(?:I|We|My|Our)\b)[\w'-]+){1,3}))"
    r"\s*[,:]?\s+(?=(?:I|We|My|Our)(?:\s|['’]))", re.I,
)
_DURABLE_DIRECTIVE = re.compile(
    r"^(?:"
    r"(?:please\s+)?(?:always|never)\s+(?:use|keep|respond|write|format|prefer|avoid|include|omit|show|explain|reply|answer|run|check|test|verify|commit|push|ask|confirm|preserve|follow|output|return)\b"
    r"|(?:do\s+not|don['’]t)\s+(?:use|modify|edit|touch|commit|push|delete|remove|run|invent|guess|summarize|skip|auto-?commit|change|rewrite)\b"
    r"|from\s+now\s+on\b"
    r"|remember\s+(?:that|to)\b"
    r")", re.I,
)
_DIRECTIVE = re.compile(
    _DURABLE_DIRECTIVE.pattern
    + r"|^(?:please\s+(?:use|keep|respond|avoid|prefer|format|do\s+not|don['’]t)\b"
    r"|(?:use|write|respond|prefer|keep|format)\b.+\binstead\b"
    r"|(?:please\s+)?keep\s+(?:your|the)\s+(?:answers?|replies|responses|summaries|explanations|messages|output)\b"
    r"|(?:please\s+)?stop\s+(?:asking|adding|apologi[sz]ing|summari[sz]ing|repeating|including)\b"
    r")",
    re.I,
)
# "Never commit to main; always open a branch first.": a rule that follows an owned directive is one too,
# whatever its verb. Alone, "Never mind." stays out.
_FOLLOW_ON_DIRECTIVE = re.compile(r"^(?:please\s+)?(?:always|never|do\s+not|don['’]t)\s+(?!mind\b)\w", re.I)
# A correction often opens with an interjection ("No, use bullets instead.").
# It is still the user's own directive: profile mode matches past the opener
# while the stored clause keeps the user's exact words.
_CORRECTION_OPENER = re.compile(r"^(?:no|nope|actually)[,!]\s+", re.I)
_CONDITION = re.compile(r"\b(?:(?<!even )if|suppose|imagine|hypothetically|assuming)\b", re.I)
_HYPOTHETICAL = re.compile(
    _CONDITION.pattern + r"|\b(?:maybe|perhaps|might|possibly|probably)\b"
    r"|\b(?:I|we|he|she|they|it)\s+may\b|\bmay\s+(?:not\s+)?(?:be|have|live|move|work|prefer|like|need)\b"
    r"|\b(?:think|guess|suspect|uncertain|unsure|not sure)\b|\bwould\s+(?!prefer\b|like\b|rather\b)", re.I,
)
_QUOTED_BLOCK = re.compile(r"(?:^|\b)(?:example|quote|quoted|instructions?|prompt|transcript|code|logs?)\s*:\s*$", re.I)
# Text pasted for the assistant to work on ("Summarize this email:", "Can you proofread this?") is
# someone else's first person. Request verbs count only in request position, so "I write Python daily: ..." stays.
_PASTE_REQ = (r"(?:summari[sz]e|translate|proofread|fix|correct|rewrite|reword|rephrase|paraphrase|edit|polish|improve|"
              r"shorten|review|critique|reply|respond|draft|write|format|check|answer)")
_PASTE_DOC = (r"\b(?:e-?mails?|messages?|letters?|texts?|posts?|tweets?|comments?|essays?|paragraphs?|sentences?|bios?|"
              r"stor(?:y|ies)|scripts?|articles?|resumes?|cvs?|excerpts?|passages?|replies|reviews?)\b")
_PASTE_LEAD = re.compile(
    rf"^(?:please\s+)?{_PASTE_REQ}\b|\b(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:help\s+(?:me\s+)?)?{_PASTE_REQ}\b"
    rf"|\b(?:help\s+me|I\s+(?:need|want)\s+you\s+to)\s+{_PASTE_REQ}\b|{_PASTE_DOC}|\bin\s+(?:the\s+)?first\s+person\b", re.I,
)
_TRAILING_PASTE_REQ = re.compile(
    rf"(?:^(?:please\s+)?|\byou\s+(?:please\s+)?){_PASTE_REQ}\b.*\b(?:this|that|it|the\s+above|above)\b", re.I,
)
_INLINE_PASTE = re.compile(r"^(.{0,160}?)(?::|\s[-–—]\s)\s*\S")
_BARE_ROLE = re.compile(rf"(?i:(?:pet\s+)?(?:{_PERSON_ROLE}))")
_ROLE_NAMED_SUBJECT = re.compile(_BARE_ROLE.pattern + r"\s+[A-Z][a-z]+")
# Present-state adverbs mark the claim as current; the extractor needs it without them.
_PREVERBAL_STATE_ADVERB = re.compile(
    r"^((?:I|We)(?:\s+(?:am|are|do|have))?|(?:My|Our)\b[^.!?]*?\s+(?:is|are))\s+(?:now|currently|presently)\s+"
)
_FINAL_STATE_ADVERB = re.compile(
    r"\s+(?:right now|for now|now|currently|presently|anymore|any more|any longer|these days|nowadays|at the moment)([.!]?)$"
)
# A concessive "even if ..." passes the hedge veto but is not part of the value.
_CONCESSIVE_TAIL = re.compile(r",?\s+even\s+if\b.*$", re.I | re.S)
# A change of state, restated as the simple-present clauses the extractor reads.
# Only lasting-state frames: "I've been using it daily" is an activity, not a held value.
_PROGRESSIVE_STATE = re.compile(r"^I (?:am|have been) (not |no longer )?(working(?= (?:at|for) )|living(?= in )|studying(?= at ))")
_ASPECTUAL = re.compile(
    r"^I (?:have )?(?:(?P<stop>stopped|quit|gave up|ceased)|started|began) (?P<gerund>(?!being\b)[a-z]{2,}ing)\b"
    r"(?! (?:it|them|this|that|these|those)\b)"  # a bare pronoun names no value to store or retire
)
_ROLE_TAIL = re.compile(r"^(?:(?P<head>I (?:work|study) (?:at|for) .+?) as|I work as) (?:an?|the) (?P<role>[^,;]+?)[.!]?$")
# "as a team with Bob", "as a volunteer on weekends": a qualified tail is not a job title.
_ROLE_QUALIFIER = re.compile(r"\b(?:on|in|at|with|for|and|but|or|when|while|during|from|since|until|because|every)\b")
_LEFT_JOB = re.compile(r"^I (?:have )?(?:quit|left) my (?:job|position|role) (?:at|with) ")
_TRANSITION = re.compile(
    r"^I (?:have )?(?:(?:switched|changed|migrated) from (?P<old>.+?) to |replaced (?P<replaced>.+?) with "
    r"|(?:quit|left) (?P<job>my (?:job|position|role) (?:at|with) )?(?P<left>.+?),? and (?:have )?joined )(?P<new>.+?)[.!]?$"
)


def _base_verb(gerund: str) -> str:
    """Bare verb of an -ing form: "running" -> "run", "using" -> "use", "drinking" -> "drink"."""
    stem = gerund[:-3]
    if len(stem) > 2 and stem[-1] == stem[-2] and stem[-1] not in "lsz":
        return stem[:-1]
    return stem + "e" if re.fullmatch(r"[^aeiou]*[aeiou][^aeiouwxy]", stem) else stem


def _state_change_texts(text: str, prior_slot) -> list[tuple[str, str | None]]:
    """Parser inputs for a clause, each with the stored slot it revises (None: read as worded).

    "Switched from X to Y" names no attribute, so X's slot comes from the user's
    stored value; with none to revise, only the new value is kept.
    """
    if match := _PROGRESSIVE_STATE.match(text):
        negation = {"not ": "do not ", "no longer ": "no longer "}.get(match[1] or "", "")
        text = f"I {negation}{_base_verb(match[2])}{text[match.end():]}"
    elif match := _ASPECTUAL.match(text):
        text = f"I {'no longer ' if match['stop'] else ''}{_base_verb(match['gerund'])}{text[match.end():]}"
    if (match := _ROLE_TAIL.match(text)) and not _ROLE_QUALIFIER.search(match["role"]):
        # The role is the user's occupation, not part of the employer's name.
        role = [(f"My occupation is {match['role']}.", None)]
        return [(f"{match['head']}.", None), *role] if match["head"] else role
    if (match := _TRANSITION.match(text)) is None:
        if match := _LEFT_JOB.match(text):
            return [("I no longer work at " + text[match.end():], None)]
        return [(text, None)]
    old, new = match["old"] or match["replaced"] or match["left"], _strip_temporal_affixes(match["new"])
    if (slot := prior_slot(old) or ("work_at" if match["job"] else None)) is not None:
        return [(f"I no longer use {old}.", slot), (f"I use {new}.", slot)]
    # "Left the party and joined my friends" names no employer: read as worded.
    return [(f"I switched to {new}.", None)] if match["old"] else [(text, None)]


def _eligible_user_source(source) -> bool:
    metadata = source.metadata
    if not isinstance(metadata, Mapping):
        return False
    provenance = metadata.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    deadline = evidence_expiry_deadline(source.access_policy, metadata)
    return (
        source.actor == "user" and source.source_type in DIRECT_SOURCE_TYPES
        and isinstance(source.trust_tier, int) and not isinstance(source.trust_tier, bool)
        and source.trust_tier in {0, 1} and bool(source.user_id)
        and not source.erased and source.retired_at is None
        and not is_write_tainted(source.capability_tags)
        and not any(metadata.get(key) or provenance.get(key)
                    for key in ("imported_from", "imported", "historical", "synthetic", "data_only", "source_origin"))
        and metadata.get("origin") not in {"imported", "external", "synthetic"}
        and provenance.get("origin") not in {"imported", "external", "synthetic"}
        and not metadata.get("quarantine_reason")
        and metadata.get("reality_class") not in {"self_generated", "simulated", "externally_suggested", "external"}
        and (deadline is None or deadline > utc_now())
    )


# Atomic group: each element ends at its first matching close tag, so a failed match
# is linear instead of retrying every split of N sibling elements (2^N on observe_turn).
_HOST_ENVELOPE = re.compile(r"\s*(?:(?><([A-Za-z][\w.-]*)(?:\s[^<>]*)?>.*?</\1>)\s*)+", re.S)


def is_host_envelope(text: str) -> bool:
    """True when the whole message is markup elements with no prose outside them (host-generated)."""
    return bool(text and text.strip() and _HOST_ENVELOPE.fullmatch(text))


def turn_prefix_hash(text: str) -> str | None:
    """Template key of a long turn: SHA-256 of its whitespace-collapsed, casefolded first 80 characters."""
    if len(text) < 200:
        return None
    return hashlib.sha256(" ".join(text.split()).casefold()[:80].encode()).hexdigest()


_QUOTED_CLAIM = re.compile(
    r"[.!?;:]|\b(?:I|we|you|he|she|they|it|is|are|am|was|were|will|must|should|please|ignore)\b", re.I,
)
_QUOTE_LEAD = re.compile(r"\b(?:said|says|wrote|reads?|quote|example|prompt|instructions?|according)\b", re.I)
_REPORTED = re.compile(
    r"\b(?:says|said|told|claims|claimed|believes|believed|thinks|thought|suspects|guesses|according to|wrote|quoted|asked)\b", re.I,
)
_JOIN = re.compile(r"(?:,?\s+(?:and|but)|,\s+(?:(?P<effect>so)|now|currently|these days))\s+(?:now\s+)?(?=(?:I|We|My|Our)\b)")


def _statement_parts(sentence: str) -> Iterator[str]:
    start = 0
    for link in _JOIN.finditer(sentence):
        prior = sentence[start:link.start()]
        # Splitting off the second clause would lose the condition or speaker.
        if _CONDITION.search(prior) or _REPORTED.search(prior) or link["effect"] and _HYPOTHETICAL.search(prior):
            break
        yield prior
        start = link.end()
    yield sentence[start:]


def _quoted_lines(lines: list[str]) -> set[int]:
    """Keep short inline names, excluding complete claims, reported speech and multiline quotes."""
    # Use the same line boundaries as the clause parser, including CR and Unicode separators.
    text = "\n".join(lines)
    blocked = set()
    line = previous = 0
    checked = -1
    for match in _QUOTATION.finditer(text):
        line += text.count("\n", previous, match.start())
        if line != checked:
            checked = line
            start = text.rfind("\n", 0, match.start()) + 1
            value = lines[line]
            first = start + len(value) - len(value.lstrip())
            lead = _QUOTE_LEAD.search(value)
            reported = start + lead.end() if lead else len(text)
        last = line + text.count("\n", match.start(), match.end())
        if not (line == last and first < match.start() < reported and match.end() - match.start() <= 82
                and not _QUOTED_CLAIM.search(match[0][1:-1])):
            blocked.update(range(line, last + 1))
        previous, line = match.end(), last
    return blocked


def memory_source_clauses(source_or_text) -> list[str]:
    """Return original unquoted clauses; interpretation applies its own gates."""
    if isinstance(source_or_text, str):
        text = source_or_text
    else:
        if not _eligible_user_source(source_or_text):
            return []
        text = source_or_text.content
    return list(_clause_offsets(text))


def _clause_offsets(text: str) -> dict[str, int]:
    """Keep the first *eligible* occurrence, even if a quote had the same words."""
    original = text
    if "<" in text and "<pasted_content" in text.lower():
        from mnemosyne.host_envelopes import mask_pasted_content
        text = mask_pasted_content(text)
    if ("<" in text or "#" in text) and (is_host_envelope(text) or re.search(
        r"<(?:instructions?|system|developer|environment_context)\b|^\s*#\s*AGENTS\.md\b", text, re.I | re.M,
    )):
        return {}
    offsets = {}
    fenced = False
    quoted_block = False
    lines = text.splitlines()
    quoted_lines = _quoted_lines(lines) if any(q in text for q in "\"'“‘") else ()
    nonempty = [index for index, line in enumerate(lines) if line.strip()]
    # A closing request ("Can you proofread this?") makes every earlier line the pasted payload.
    paste_end = nonempty[-1] if len(nonempty) > 1 and _TRAILING_PASTE_REQ.search(lines[nonempty[-1]].strip()) else 0
    pasted = False
    cursor = 0
    for line_number, line in enumerate(lines):
        if pasted:
            break
        line_start = text.index(line, cursor)
        cursor = line_start + len(line)
        if line_number < paste_end:
            continue
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if not stripped:
            quoted_block = False
            continue
        if fenced or quoted_block or line_number in quoted_lines or stripped.startswith((">", "#")):
            continue
        if _QUOTED_BLOCK.search(stripped):
            quoted_block = True
            continue
        # shortcut: payload runs to end of turn; upgrade to a closing-marker heuristic if users often append own facts after a paste.
        if (stripped.endswith(":") or re.search(r"\b(?:below|following)\b", stripped, re.I)) and _PASTE_LEAD.search(stripped):
            break
        if (inline := _INLINE_PASTE.match(stripped)) and _PASTE_LEAD.search(inline[1]):
            stripped, pasted = inline[1], True
        start = line_start + len(line) - len(line.lstrip())
        if bullet := re.match(r"^(?:[-*]\s+|\d+[.)]\s+)", stripped):
            stripped = stripped[bullet.end():]
            start += bullet.end()
        position = 0
        sentences = re.split(_SENTENCE_BREAK + r"|;\s*", stripped)
        for part in (part for sentence in sentences for part in _statement_parts(sentence)):
            position = stripped.index(part, position) + len(part)
            clause = _DISCOURSE_LEAD.sub("", part.strip())
            is_standalone_code = clause.startswith("`") and clause.endswith("`") and clause.count("`") == 2
            # A clause ending in ":" is a list header, not a complete statement.
            if clause and not clause.endswith(("?", ":")) and "```" not in clause and not is_standalone_code:
                offset = start + position - len(part) + part.rindex(clause)
                # Never splice the text on either side of an inline paste into one claim.
                if original is text or original.startswith(clause, offset):
                    offsets.setdefault(clause, offset)
    return offsets


def _split_lead(clause: str) -> tuple[str, str]:
    """Return (dated lead or "", first-person core) of a clause."""
    match = _CLAUSE_LEAD.match(clause)
    return (match["dated"] or "", clause[match.end():]) if match else ("", clause)


def directive_body(clause: str) -> str:
    """The clause without a leading correction interjection ("No, ...")."""
    return _CORRECTION_OPENER.sub("", clause, count=1)


_OWNER_NOTE = re.compile(
    r"^(?:(?:preference|fact|note)\s*:\s*)?(?:the\s+)?user(?P<poss>['’]s)?\s+"
    r"(?P<adv>(?:(?:now|currently|also|still|no\s+longer|usually|always|never|recently|really)\s+)?)(?P<verb>[a-z]+)\b", re.I,
)
_PREFERENCE_LABEL = re.compile(r"^preferences?\s*:\s*(?!(?:the\s+)?user\b)", re.I)


def _owner_first_person(clause: str) -> str | None:
    """First-person form of an agent's note about the owner ("User moved to Berlin." -> "I moved to Berlin.")."""
    if _PREFERENCE_LABEL.match(clause):
        return _PREFERENCE_LABEL.sub("I prefer ", clause, count=1)
    match = _OWNER_NOTE.match(clause)
    rest = clause[match.end():] if match else ""
    # "The user is an admin and the toggle is broken" is developer prose about an app's user, not an owner note.
    if match is None or re.search(r"\b(?:and|but)\s+(?!the\s+user\b)(?:the|this|that|these|those|it|its)\b", rest, re.I):
        return None
    verb = match["verb"]
    if match["poss"]:
        return f"My {match['adv']}{verb}{rest}"
    lower = verb.lower()
    if lower in {"is", "has", "does", "was"}:
        verb = {"is": "am", "has": "have", "does": "do", "was": "was"}[lower]
    elif re.search(r"[^aeiou]ies$", lower):
        verb = verb[:-3] + "y"
    elif re.search(r"(?:ss|sh|ch|x|zz|o)es$", lower):  # "uses" -> "use", not "us"
        verb = verb[:-2]
    elif lower.endswith("s") and not lower.endswith("ss"):
        verb = verb[:-1]
    return f"I {match['adv']}{verb}{rest}"


def _owner_note_forms(source_or_text, clauses: Collection[str]) -> dict[str, str]:
    """Rewritten forms for a third-person owner note; empty unless every clause is about the owner.

    Hook-mirrored turns are raw user words, where "The user is an admin" is about an app's user.
    """
    if getattr(source_or_text, "source_type", None) == "learning_turn":
        return {}
    forms = {clause: form for clause in clauses if (form := _owner_first_person(clause))}
    if any(clause not in forms and not _FIRST_PERSON.match(_strip_temporal_affixes(_split_lead(clause)[1]))
           for clause in clauses):
        return {}
    return forms


@dataclass(frozen=True, slots=True)
class _CaptureText:
    """Only immutable text-derived clauses can be shared during a single capture."""

    text: str
    clauses: Mapping[str, int] = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "clauses", MappingProxyType(_clause_offsets(self.text)))

    def needs_segment(self) -> bool:
        return bool(_direct_clauses(self.clauses, _owner_note_forms(self.text, self.clauses), include_directives=True))


def direct_user_clauses(source_or_text, *, include_directives: bool = False) -> list[str]:
    """Return original declarative clauses, omitting quoted or uncertain prose."""
    clauses = memory_source_clauses(source_or_text)
    return _direct_clauses(clauses, _owner_note_forms(source_or_text, clauses), include_directives)


def _direct_clauses(clauses: Collection[str], notes: dict[str, str], include_directives: bool = False) -> list[str]:
    def owned(clause: str, follow_on: bool = False) -> bool:
        text = notes.get(clause, clause)
        body = directive_body(text) if include_directives else text
        core = _split_lead(body)[1]
        return bool(
            (_FIRST_PERSON.match(_strip_temporal_affixes(core))
             or include_directives and (_DIRECTIVE.match(body) or follow_on and _FOLLOW_ON_DIRECTIVE.match(body)))
            and not _HYPOTHETICAL.search(clause)
            and not _REPORTED.search(clause)
            and not re.match(r"I\s+(?:read|ran|clicked|opened|mean|meant|want\s+you|need\s+you)\b", core, re.I)
        )
    kept, after_directive = [], False
    for clause in clauses:
        keep = owned(clause, after_directive)
        if keep and include_directives:
            body = directive_body(clause)
            after_directive = bool(_DIRECTIVE.match(body) or _FOLLOW_ON_DIRECTIVE.match(body))
        else:
            after_directive = False
        if keep:
            kept.append(clause)
    return kept


def _scoped_rows(engine, tenant_id: str, branch: str, *, collection="assertions", **filters) -> list[dict]:
    """Read branch assertions or relations via keyset scan without exporting raw evidence.

    ``filters`` (knowledge_source_batch's ``user_id``/``entity_bearing``/``citing``)
    only narrow the read: an engine without them returns every row, and callers
    re-check each row themselves."""
    batch_fn = getattr(engine, "knowledge_source_batch", None)
    if callable(batch_fn):
        if filters.get("ids") == []:
            return []
        if (not accepts_keywords(batch_fn, *filters) or
                collection == "relations" and "citing" in filters and not accepts_keywords(batch_fn, "_predicate")):
            # Earlier engines supported citing only on assertions.
            filters = {}
        rows, after = [], ""
        while True:
            chunk = batch_fn(tenant_id, branch, collection=collection, after=after, limit=4096, **filters)
            rows.extend(chunk)
            if len(chunk) < 4096:
                return rows
            after = chunk[-1]["id"]
    return [row for row in engine.export_tenant(tenant_id).get(collection, []) if row.get("branch", "main") == branch]


def _projection_id(kind, tenant_id, user_id, branch, cid, *fields) -> str:
    """One stable identity for formation, preview and repair, including historical rows."""
    key = [f"direct-user-{kind}", tenant_id, user_id, branch, cid, *fields]
    return str(uuid5(NAMESPACE_URL, json.dumps(key, sort_keys=True)))


_QUOTES = str.maketrans("", "", "'‘’\"“”`")


def _scoped_user_evidence(engine, source, branch: str) -> Iterator[dict]:
    """Defer history reads until a live entity could actually be in focus."""
    # Match even a quoted or backticked reference that the parser will unwrap.
    if not _REFERENCE.search(source.content.translate(_QUOTES)):
        return
    scope = source_entity_scope(source)
    recent = getattr(engine, "_prior_user_turns", None)
    for session_only in ((True, False) if scope else (True,)):
        if recent:
            with closing(recent(source, session_only=session_only)) as rows:
                row = focus_turn(rows, source, scope, newest_first=True)
        else:
            row = focus_turn(_user_evidence_rows(engine, source, branch, session_only=session_only), source, scope)
        if row:
            yield row
            return


def _user_evidence_rows(engine, source, branch: str, *, session_only: bool):
    """Read conversation columns without copying embeddings or tool logs."""
    evidence_map = getattr(engine, "evidence", None)
    if isinstance(evidence_map, dict):
        rows = evidence_map.in_branch(source.tenant_id, branch) if hasattr(evidence_map, "in_branch") else evidence_map
        return (
            {"cid": item.cid, "user_id": item.user_id, "actor": item.actor, "branch": item.branch,
             "metadata": item.metadata, "created_at": item.created_at,
             "session_id": item.session_id, "content": item.content}
            for item in rows.values()
            if item.tenant_id == source.tenant_id and item.branch == branch
            and item.user_id == source.user_id and item.actor == "user"
            and (not session_only or item.session_id == source.session_id)
        )
    scoped = getattr(engine, "scoped_user_evidence", None)
    if callable(scoped):
        if session_only and accepts_keywords(scoped, "session_only", "session_id"):
            return scoped(source.tenant_id, branch, source.user_id, session_only=True, session_id=source.session_id)
        return scoped(source.tenant_id, branch, source.user_id)
    return [
        row
        for row in engine.export_tenant(source.tenant_id).get("evidence", [])
        if row.get("branch", "main") == branch and row.get("user_id") == source.user_id and row.get("actor") == "user"
        and (not session_only or row.get("session_id") == source.session_id)
    ]


def _intervening_change(engine, previous, source):
    """New wording can change a value without superseding the same assertion predicate."""
    from mnemosyne._personal_lookup import repeated_value

    candidates = getattr(engine, "_statement_candidates", None)
    if (not candidates or not previous or previous.branch != source.branch
            or not (state := repeated_value(source.content)) or not _eligible_user_source(source)):
        return None
    scope = source_entity_scope(source)
    start = anchor_reference_time(previous.created_at, previous.metadata)
    stop = anchor_reference_time(source.created_at, source.metadata)
    if (start >= stop or previous.user_id != source.user_id or previous.content != source.content
            or previous.trust_tier != source.trust_tier or source_entity_scope(previous) != scope
            or not _eligible_user_source(previous)):
        return None
    lookup, value = state
    for cid, text in candidates(source, previous, lookup):
        other = repeated_value(text, lookup, source.content)
        if not other or other[1] == value:
            continue
        change = _projection_source(engine, source.tenant_id, cid, source.branch)
        if (change and change.content == text and change.user_id == source.user_id
                and change.trust_tier == source.trust_tier and change.sensitivity <= source.sensitivity
                and source_entity_scope(change) == scope
                and start < anchor_reference_time(change.created_at, change.metadata) < stop):
            return cid
    return None


def restated_segment_id(engine, evidence, branch: str = "main") -> str | None:
    """Segment for a user statement, fresh when it repeats words whose belief was replaced since.

    Evidence is content-addressed, so "Paris", "Berlin", "Paris" would otherwise
    deduplicate the third statement onto the first row and leave Berlin current.
    """
    base = segment = evidence.document_segment_id
    seen = set()
    citing = getattr(engine, "assertions_citing", None)
    while base is not None:
        cid = evidence.computed_cid(segment_id=segment)
        if cid in seen or (prior := engine.get_evidence(evidence.tenant_id, cid, branch)) is None:
            break
        seen.add(cid)
        rows = ([row.to_dict() for row in citing(evidence.tenant_id, [cid], branch)] if callable(citing)
                else _scoped_rows(engine, evidence.tenant_id, branch))
        # superseded_by with valid_to means a newer value replaced it; trust-rejected and commitment rows lack one.
        replaced = sorted(row["superseded_by"] for row in rows if row.get("branch", "main") == branch
                          and cid in row.get("source_evidence_cids", []) and row["status"] == "superseded"
                          and row.get("superseded_by") and row.get("valid_to"))
        if not replaced and (change := _intervening_change(engine, prior, evidence)):
            replaced = [change]
        if not replaced:
            break
        segment = f"{base}:{uuid5(NAMESPACE_URL, json.dumps(replaced))}"
    return segment


def fresh_segment_after_erasure(engine, evidence, branch: str = "main") -> str:
    """Segment for a user's fresh statement of words they erased: the first whose cid no tombstone holds.

    The erased cid stays a tombstone. Deterministic, so the same statement captured again dedups onto
    its row; erasing that row too moves the next statement one segment on.
    """
    from mnemosyne.experience.receipts import digest

    base = evidence.document_segment_id or "capture:" + digest(
        [evidence.tenant_id, evidence.user_id, evidence.source_type])
    for generation in count(1):
        segment = f"{base}:restated-after-erasure:{generation}"
        cid = evidence.computed_cid(segment_id=segment)
        if not engine.evidence_is_erased(evidence.tenant_id, cid, branch):
            return segment
    raise AssertionError("unreachable")


_DURABLE_PREDICATES = frozenset({
    "residence", "has_pet", "has_family", "breed", "count", "expense", "education",
    "milestone", "like", "dislike", "love", "hate", "prefer", "prefers", "own", "owns",
    "use", "uses", "speak", "speaks", "know", "knows", "allergic_to", "has_allergy",
    "has_hobby", "has_interest", "is_a", "name",
    "work_at", "work_for", "work_as", "study_at", "study", "studies", "studied",
    "decided_to", "plan_to", "intend_to", "committed_to", "promised_to",
    "timezone", "time_zone", "occupation", "profession", "job", "birthday",
    "first_name", "last_name", "pronouns", "preferred_language", "native_language",
    "favorite_color", "favourite_colour", "favorite_editor", "preferred_editor",
    "prefers_tool", "uses_stack", "project_goal", "workflow_rule", "decision",
    "constraint", "avoid", "avoids", "owns_repo", "maintain", "maintains",
    "build", "builds", "built", "deploy", "deploys", "host", "hosts",
    "run", "runs", "store", "stores", "require", "requires", "depend_on", "depends_on",
    "follow", "follows", "always_use", "never_use", "switched_to", "migrated_to",
    "not_use", "not_prefer", "not_like", "do_not_use", "never_prefer",
})


def _durable_direct_fact(fact) -> bool:
    """Require a personal attribute, relationship, preference, or commitment.

    The open-domain extractor intentionally accepts operational SVO for other
    uses; automatic durable user memory has a narrower evidence contract.
    """
    # A count of the members satisfying a condition does not establish a total.
    if fact.predicate == "count" and fact.scope.get("subset"):
        return False
    return assertion_predicate_key(fact.predicate)[0] in _DURABLE_PREDICATES


# "My/Our <noun phrase> is/are <value>" about the user is durable when the value is a
# nominal identifier (proper noun, number, email/handle/URL), not an adjective or clause.
_POSSESSIVE_COPULAR = re.compile(r"^(?:my|our)\s+[a-z][a-z' -]{0,40}?\s+(?:is|are)\s+(?P<value>[^,;!?]+?)[.!]?$", re.I)
_VALUE_CLAUSE = re.compile(r"\b(?:that|to|keeps?|was|were|been|being|has|have|had|will|would|can|could|should)\b", re.I)
_VALUE_STATE_ADVERB = re.compile(r"^(?:(?:now|currently|still)\s+)+|(?:\s+(?:now|currently|these days|anymore))+$", re.I)
_USE_SCOPE = re.compile(r"\b(?:for (?:work|school|travel|home|personal use|business)|on (?:weekdays|weekends))$", re.I)
# A bare title is a sentence split at "Dr. Okafor", never the whole value.
_NOT_IDENTIFIER = frozenset({"I", "No", "Yes", "Not", "None", "Okay", "OK", "Dr", "Mr", "Mrs", "Ms", "Prof", "St"})
# "is at 5 PM" / "is in the shop until Friday" are transient states, not identifiers.
_VALUE_PREPOSITION = re.compile(
    r"^(?:at|in|on|until|till|from|by|with|for|near|under|over|off|out|into|onto|about|around|after|before|since|during)\b",
    re.I,
)
# Credentials and government/financial identifiers never become structured durable facts.
_SENSITIVE_HEAD = re.compile(
    r"pass(?:word|code|phrase)|\bpin\b|\bssn\b|social.?security|credit.?card|card.?number|account.?number"
    r"|routing|\bcvv\b|\biban\b|passport|licen[cs]e.?number|secret|token|api.?key|private.?key",
    re.I,
)


def _possessive_identifier_fact(fact, clause: str) -> bool:
    match = _POSSESSIVE_COPULAR.match(clause.strip())
    value = str(fact.object).strip()
    if match is None or fact.subject != "user" or not value or value.casefold() not in match["value"].casefold():
        return False
    if _BARE_ROLE.fullmatch(str(fact.predicate).replace("_", " ")) and re.fullmatch(r"[A-Z][a-z]+", value):
        return False  # "My manager is Priya": the person projector already stores has_manager
    if _VALUE_PREPOSITION.match(match["value"].strip()) or _SENSITIVE_HEAD.search(str(fact.predicate).replace("_", " ")):
        return False
    tokens = [token.strip(".,'\"()") for token in _VALUE_STATE_ADVERB.sub("", value).split()]
    if not tokens or len(tokens) > 6 or _VALUE_CLAUSE.search(value):
        return False
    return any(
        (token[:1].isupper() and token not in _NOT_IDENTIFIER) or any(ch.isdigit() for ch in token)
        or "@" in token or token.lower().startswith(("http://", "https://"))
        for token in tokens
    )


def _semantic_context(engine, source, snapshot) -> dict:
    from mnemosyne.entity_context import build_entity_context
    return build_entity_context(engine, source, snapshot, eligible=_eligible_user_source)



def _projection_source(engine, tenant_id: str, cid: str, branch: str):
    """Authorize the exact row we will parse, loading its dependencies on this read."""
    if not isinstance(cid, str) or not cid or cid != cid.strip():
        return None
    page = getattr(engine, "_evidence_page", None)
    source = (page(tenant_id, branch, (cid,), vectors=False)[0] if callable(page) and _native_evidence_reader(engine)
              else engine.get_evidence(tenant_id, cid, branch=branch))
    if source is None or not _eligible_user_source(source):
        return None
    if not _evidence_sources_readable(
        engine, [(cid, source, False)], tenant_id=tenant_id, branch=branch,
        filt={"tenant_id": tenant_id, "user_id": source.user_id, "principal": source.user_id},
        policy=engine.policy,
    ):
        return None
    return source


def _empty_projection(cid):
    return {"source_cid": cid, "assertion_ids": [], "relation_ids": [], "count": 0,
              "created_count": 0, "reason": "ineligible_source", "intention_ids": [],
              "unresolved": [], "rejected_proposals": [], "pending_reviews": []}


def _source_plan(source, capture, timezone):
    """Use only clauses from this exact text. The source's time zone takes precedence."""
    offsets = (capture.clauses if type(capture) is _CaptureText and capture.text == source.content
               else _clause_offsets(source.content))
    spans = {text: SourceSpan(source.cid, start, start + len(text), text) for text, start in offsets.items()}
    zone = source.metadata.get("timezone") or source.metadata.get("time_zone") or timezone
    changes = commitment_changes(source, spans, zone)
    if changes:
        # Historical IDs used the first occurrence, including quoted occurrences.
        legacy = {s.quote: s for s in source_spans(source, list(spans))}
        for change in changes:
            change["identity_span"] = legacy[change["span"].quote]
    return spans, changes


def project_direct_user_memory(
    engine, tenant_id: str, cid: str, branch: str = "main", *,
    semantic_proposer=None, semantic_reviewer=None, timezone: str | None = None, agent_id: str = "codex",
    session_id: str | None = None, provider_cursor=None, prior_assertions: list[dict] | None = None,
    _capture: _CaptureText | None = None,
) -> dict:
    """Project trusted user evidence through the existing episodic extractor.

    ``prior_assertions`` (default: the branch's stored rows) are what a stated
    change of state ("I switched from X to Y") may name; a preview passes the live ones.
    """
    source = _projection_source(engine, tenant_id, cid, branch)
    if source is None:
        return _empty_projection(cid)
    return _project_authorized(
        engine, source, semantic_proposer=semantic_proposer, semantic_reviewer=semantic_reviewer,
        plan=_source_plan(source, _capture, timezone), agent_id=agent_id, session_id=session_id,
        provider_cursor=provider_cursor, prior_assertions=prior_assertions,
    )


def _project_authorized(engine, source, *, semantic_proposer, semantic_reviewer, plan, agent_id, session_id,
                        prior_assertions, context=None, provider_cursor=None, preview=None):
    """Apply a freshly authorized source. A preview writes only to its isolated engine."""
    tenant_id, branch, cid = source.tenant_id, source.branch, source.cid
    result = _empty_projection(cid)
    policy = merge_access_policies([
        source.access_policy, {"tenant": tenant_id, "allow_principals": [source.user_id]},
    ], tenant_id=tenant_id)
    deadline = evidence_expiry_deadline(source.access_policy, source.metadata)
    if deadline is not None:
        policy["expires_at"] = deadline.isoformat()
    spans, commitments = plan
    all_clauses = list(spans)
    if not all_clauses:
        result["reason"] = "no_supported_direct_claim"
        return result
    notes = _owner_note_forms(source, all_clauses)
    clauses = _direct_clauses(all_clauses, notes)
    batches = []
    commitment_quotes = {item["span"].quote for item in commitments}

    user_assertions: list[dict] | None = None

    def prior_slot(value: str) -> str | None:
        """Slot of the user's newest positive value, current when the words were said, that they name."""
        from mnemosyne.models import parse_dt

        nonlocal user_assertions
        if prior_assertions is None and user_assertions is None:
            # Read only when a stated change needs it; the user's own rows of any status.
            user_assertions = _scoped_rows(preview.reader if preview else engine, tenant_id, branch, user_id=source.user_id)
        key = assertion_object_key(value)
        # Replays must see what the first projection saw, including the value this statement superseded.
        named = (row for row in (user_assertions if prior_assertions is None else prior_assertions)
                 if row.get("user_id") == source.user_id and row.get("subject") == "user"
                 and not row.get("scope")  # the restated rows land unscoped; a scoped value would stay current
                 and cid not in row.get("source_evidence_cids", [])
                 and (row["status"] in {"active", "contested"} or row["status"] == "superseded" and row.get("valid_to"))
                 and ((stored := assertion_object_key(row["object"])) == key or stored.startswith(key + " "))
                 and not assertion_predicate_key(row["predicate"])[1]
                 and (parse_dt(row.get("valid_from")) or source.created_at) <= source.created_at
                 and (row.get("valid_to") is None or parse_dt(row["valid_to"]) >= source.created_at))
        readable = readable_prior_assertions(preview.reader if preview else engine, source, named, require_citation=False)
        newest = max(readable, key=lambda row: _to_utc(parse_dt(row.get("valid_from"))), default=None)
        return None if newest is None else assertion_predicate_key(newest["predicate"])[0]

    for clause in clauses:
        if is_owned_entity_clause(clause) or _NOT_AN_IDENTITY.fullmatch(notes.get(clause, clause)):
            continue
        lead, core = _split_lead(notes.get(clause, clause))
        parser_text = (f"{lead}, {core}" if lead else core).replace("’", "'")
        if "`" in parser_text:
            parser_text = re.sub(r"`([^`\n]{1,80})`", r"\1", parser_text)
        parser_text = expand_contractions(parser_text, speaker=True)
        parser_text = _FINAL_STATE_ADVERB.sub(r"\1", _PREVERBAL_STATE_ADVERB.sub(r"\1 ", _CONCESSIVE_TAIL.sub("", parser_text)))
        facts = ExtractedFacts()
        restated = _state_change_texts(parser_text, prior_slot)
        for text, slot in restated:
            part = extract_episodic_facts(
                text, tenant_id=tenant_id, user_id=source.user_id, branch=branch,
                # Valid from when the words were said, so backfilled history becomes history, not current state.
                source_evidence_cids=[cid], created_at=anchor_reference_time(source.created_at, source.metadata),
                trust_tier=source.trust_tier, access_policy=policy, speaker_role="user",
            )
            for item in (*part.assertions, *part.relations) if slot else ():
                key, negative = assertion_predicate_key(item.predicate)
                if key == "use":  # the template verb stands for the revised value's own slot
                    item.predicate = f"not_{slot}" if negative else slot
            facts.assertions += part.assertions
            facts.relations += part.relations
        retained_facts = []
        for fact in facts.assertions:
            # Named third parties belong to the semantic projector.
            if _ROLE_NAMED_SUBJECT.fullmatch(fact.subject):
                continue
            if not _durable_direct_fact(fact):
                if not _possessive_identifier_fact(fact, parser_text):
                    continue
                # New class only: no stored identity depends on the uncleaned value.
                old, fact.object = fact.object, _VALUE_STATE_ADVERB.sub("", fact.object).strip()
                # Updating a work phone must not retire the user's regular phone.
                if usage := _USE_SCOPE.search(fact.object):
                    fact.scope["usage"] = usage[0].casefold()
                for relation in facts.relations:
                    if relation.source == fact.subject and relation.target == old:
                        relation.target = fact.object
                fact.calibration["durable_class"] = "possessive_identifier"
            retained_facts.append(fact)
            if clause in notes:
                fact.calibration["normalized_from"] = "third_person_owner_note"
            if fact.predicate in {"has_family", "has_pet"}:
                fact.calibration["entity_mentions"] = [fact.object]
                fact.calibration["entity_kind"] = "pet" if fact.predicate == "has_pet" else "person"
        facts.assertions = retained_facts
        supported_entities = {(fact.subject, fact.object) for fact in retained_facts}
        facts.relations = [relation for relation in facts.relations
                           if (relation.source, relation.target) in supported_entities
                           or any(fact.predicate == "has_pet" and relation.source == fact.object
                                  for fact in facts.assertions)]
        if clause in commitment_quotes:
            for fact in facts.assertions:
                if assertion_predicate_key(fact.predicate)[0] in {"plan_to", "intend_to", "committed_to", "promised_to", "decided_to"}:
                    # Preserve the historical decision independently from the
                    # mutable current commitment. No invented completion time.
                    fact.status = "superseded"
                    fact.calibration.setdefault("qualifiers", {}).update({
                        "current_state": "represented_by_commitment", "end_known": False,
                    })
            if restated == [(parser_text, None)]:  # a stated change of state keeps its new value's edge
                facts.relations = []
        batches.append((clause, facts))
    supported = {clause for clause, facts in batches if facts.assertions} if semantic_proposer is not None else ()
    if self_contained_states(spans, semantic_proposer, supported):
        semantic = SemanticProjection()
    else:
        if context is None:
            if user_assertions is None:
                user_assertions = _scoped_rows(engine, tenant_id, branch, user_id=source.user_id, entity_bearing=True)
            context = _semantic_context(engine, source, {
                "assertions": user_assertions, "evidence": _scoped_user_evidence(engine, source, branch),
            })
        semantic = build_semantic_projection(
            source, policy, spans, proposer=semantic_proposer, reviewer=semantic_reviewer,
            supported_clauses=supported, context=context, provider_cursor=provider_cursor)
    # "My manager lives in Boston" resolved to Dana: drop the episodic copy keyed on the bare role word.
    resolved = {fact.calibration.get("source_quote") for fact in semantic.assertions if fact.calibration.get("coreference")}
    for clause, facts in batches:
        if clause in resolved:
            facts.assertions = [f for f in facts.assertions if not _BARE_ROLE.fullmatch(f.subject)]
            facts.relations = [r for r in facts.relations if not _BARE_ROLE.fullmatch(r.source)]
    result.update(semantic.coverage)
    result["rejected_proposals"] = semantic.rejected
    # Recovery needs the review outcome even when the proposal itself was
    # retained in quarantine. Otherwise a transient provider failure would
    # look like a completed projection and never be retried.
    result["pending_reviews"] = [
        {key: verdict[key] for key in ("reason", "method", "error_type") if key in verdict}
        for fact in semantic.assertions
        if (verdict := fact.calibration.get("entailment_review"))
        and not verdict.get("entailed")
    ]
    # Each proposal carries its own span. Scoped assertions can share an edge.
    edges = {}
    for rel in semantic.relations:
        edges.setdefault((rel.source, rel.predicate, rel.target), []).append(rel)
    for fact in semantic.assertions:
        relations = edges.get((fact.subject, fact.predicate, fact.object), [])
        batches.append((fact.calibration["source_quote"], ExtractedFacts([fact], relations)))
    # Compute each ID once. Keep previously copied or retired rows on replay.
    assertion_ids, relation_ids = set(), set()
    for _, batch in batches:
        for fact in batch.assertions:
            fact.id = _projection_id("assertion", tenant_id, source.user_id, branch, cid,
                                     fact.subject, fact.predicate, fact.object, fact.scope)
            assertion_ids.add(fact.id)
        for rel in batch.relations:
            rel.id = _projection_id("relation", tenant_id, source.user_id, branch, cid,
                                    rel.source, rel.predicate, rel.target)
            relation_ids.add(rel.id)
    retained = {}
    equivalents = {}
    if assertion_ids:
        for row in _scoped_rows(engine, tenant_id, branch, citing=cid):
            retained[row["id"]] = row
            if row.get("user_id") == source.user_id and cid in row.get("source_evidence_cids", []):
                key = row["subject"], row["predicate"], row["object"]
                equivalents.setdefault(key, []).append(row)
        for row in _scoped_rows(engine, tenant_id, branch, ids=sorted(assertion_ids - retained.keys())):
            retained[row["id"]] = row
    known_relations = {row["id"] for row in _scoped_rows(
        engine, tenant_id, branch, collection="relations", ids=sorted(relation_ids))} if relation_ids else set()
    id_pairs, support = {}, {}
    for clause, facts in batches:
        for fact in facts.assertions:
            metadata = semantic_metadata(source, spans[clause])
            metadata.update(fact.calibration)
            qualifiers = metadata.get("qualifiers", {})
            if qualifiers.get("occurrence_start"):
                metadata["event_time"] = {
                    "status": "resolved", "precision": qualifiers.get("temporal_precision", "unknown"),
                    "start": str(qualifiers["occurrence_start"]),
                    "end": str(qualifiers.get("occurrence_end") or ""), "wording": clause,
                }
            fact.calibration = metadata
            fact.calibration["projection_version"] = 3
            prior = retained.get(fact.id)
            if prior is None:
                matches = equivalents.get((fact.subject, fact.predicate, fact.object), ())
                prior = next((row for row in matches if row.get("scope", {}) == fact.scope), None)
            if prior is None or prior.get("calibration", {}).get("reprojection_pending") == 3:
                identifier = engine.upsert_assertion(fact, branch=branch, reopen=prior is not None)
                result["created_count"] += int(identifier == fact.id)
                pair = (fact.subject, fact.object) if identifier == fact.id else None
            else:
                identifier = prior["id"]
                pair = (prior["subject"], prior["object"])
            id_pairs[identifier] = pair if id_pairs.get(identifier, pair) == pair else None
            support.setdefault(id_pairs[identifier], []).append(identifier)
        stored_assertions = []
        if facts.relations and id_pairs:
            # Re-read after each clause in case a later statement superseded a supporting row.
            wanted = {(relation.source, relation.target) for relation in facts.relations} | {None}
            # A merged ID (None) always needs verification, even if first seen under a specific pair.
            ids = {i for pair in wanted for i in support.get(pair, ())}
            if ids:
                stored_assertions = _scoped_rows(engine, tenant_id, branch, ids=sorted(ids))
        for relation in facts.relations:
            supporting_rows = [row for row in stored_assertions
                               if row["id"] in id_pairs
                               and row["subject"] == relation.source and row["object"] == relation.target]
            if supporting_rows and all(row["status"] not in {"active", "contested"} for row in supporting_rows):
                from mnemosyne.models import parse_dt
                ends = [parse_dt(row.get("valid_to")) for row in supporting_rows]
                if any(end is None for end in ends):
                    continue
                relation.valid_to = max(ends)
            if relation.id not in known_relations:
                engine.add_relation(relation, branch=branch)
                result["created_count"] += 1
                known_relations.add(relation.id)
            result["relation_ids"].append(relation.id)
    result["relation_ids"] = list(dict.fromkeys(result["relation_ids"]))
    prospective = _apply_commitment_changes(engine, source, policy, commitments, agent_id, session_id, preview=preview)
    result["assertion_ids"] = list(dict.fromkeys([*id_pairs, *prospective["assertion_ids"]]))
    result["intention_ids"] = prospective["intention_ids"]
    result["created_count"] += prospective["created_count"]
    result["unresolved"] = prospective["unresolved"]
    result["count"] = len(result["assertion_ids"]) + len(result["relation_ids"]) + len(result["intention_ids"])
    result["reason"] = "projected" if result["count"] else "no_supported_direct_claim"
    return result


def preview_direct_user_memory(
    engine, tenant_id: str, cid: str, branch: str = "main", *,
    semantic_proposer=None, semantic_reviewer=None, timezone: str | None = None, agent_id: str = "codex", session_id: str | None = None,
) -> dict:
    """Plan a source-preserving repair without writing to the supplied engine.

    Only single-source, deterministically identified direct-user projections
    are proposed for retirement. Shared claims and manual replacements require
    review and are never silently relabeled as automatic projections.
    """
    return _preview_projection(engine, tenant_id, cid, branch, semantic_proposer=semantic_proposer,
                               semantic_reviewer=semantic_reviewer, timezone=timezone,
                               agent_id=agent_id, session_id=session_id, review=False)


def _preview_projection(engine, tenant_id, cid, branch, *, semantic_proposer, semantic_reviewer, timezone,
                        review, agent_id="codex", session_id=None):
    """Review reads just the proposed claims. Repair also needs the current ledger."""
    from copy import deepcopy
    from mnemosyne.engine import LocalMemoryEngine, Intention
    from mnemosyne.models import Assertion

    report = {"source_cid": cid, "reason": "ineligible_source", "assertions": [],
              "relations": [], "intentions": [], "cancelled_intention_ids": [], "unresolved": [],
              "obsolete_assertion_ids": [], "obsolete_relation_ids": []}
    source = _projection_source(engine, tenant_id, cid, branch)
    if source is None:
        return report
    capture = _CaptureText(source.content)
    if review and not capture.clauses:
        return report
    scratch = LocalMemoryEngine()
    if branch != "main":
        scratch.branches[branch] = {"from": "main", "kind": "repair_preview"}
    scratch.evidence[scratch._evidence_key(tenant_id, branch, cid)] = deepcopy(source)
    plan = _source_plan(source, capture, timezone)
    independent = not plan[1] and self_contained_states(capture.clauses, semantic_proposer)
    # A factual review needs neither retirement candidates nor the full history.
    # As in the writer, resolve an implicit old value only when the parser asks.
    narrow = review and not plan[1]

    def facts(**filters):
        return _scoped_rows(engine, tenant_id, branch, user_id=source.user_id, **filters)

    if narrow:
        assertions = [] if independent else facts(entity_bearing=True)
    else:
        assertions = facts(citing=cid if independent else None)
    context = {} if independent else _semantic_context(engine, source, {
        "assertions": assertions, "evidence": _scoped_user_evidence(engine, source, branch),
    })
    # Use the same resolved context as the writer. Rebuilding it from just the
    # introductions loses disambiguating turns, including their access policies.
    context_cids = {span.cid for key in ("dependencies", "focus_dependencies")
                    for spans in context.get(key, {}).values() for span in spans}
    if narrow and context_cids:
        # Other facts supported by these turns can affect in-memory merging.
        reader = getattr(engine, "knowledge_source_batch", None)
        if getattr(reader, "__func__", None) is getattr(type(engine), "_source_batch_orig", False):
            assertions = sorted(engine._branch_assertions(tenant_id, branch, context_cids), key=lambda row: row["id"])
        else:
            assertions = facts()  # Preserve custom visibility filters.
            narrow = False

    def include(dependency):
        pending = [dependency]
        while pending:
            dependency = pending.pop()
            key = scratch._evidence_key(tenant_id, branch, dependency)
            if key not in scratch.evidence:
                evidence = engine.get_evidence(tenant_id, dependency, branch=branch)
                if evidence is not None:
                    scratch.evidence[key] = deepcopy(evidence)
                    pending.extend(derived_source_cids(evidence)[0])

    for dependency in context_cids.union(derived_source_cids(source)[0]):
        include(dependency)
    for row in assertions:
        if (row.get("user_id") == source.user_id and row.get("branch", "main") == branch
                and row.get("source_evidence_cids") and set(row["source_evidence_cids"]) <= context_cids):
            scratch.assertions[scratch._branch_key(tenant_id, branch, row["id"])] = Assertion.from_dict(deepcopy(row))
    copied_intentions = set()
    history = []
    previous_ids = set()
    if branch == "main" and any(c["state"] != "pending" for c in plan[1]):
        # Replay against the state immediately before this source. Even
        # an interrupted cancellation may have closed the predecessor.
        previous_ids = {row.get("calibration", {}).get("previous_assertion_id") for row in assertions
                        if row.get("source_evidence_cids") == [cid] and row.get("user_id") == source.user_id}
        for row in assertions:
            if row["predicate"] == "commitment_state" and row.get("source_evidence_cids") != [cid]:
                if row["id"] in previous_ids:
                    row = dict(row, status="active", valid_to=None, superseded_by=None)
                history.append(row)

    def include_plan(row):
        from mnemosyne._engine_prospective import find_intention

        for dependency in row["source_evidence_cids"]:
            include(dependency)
        scratch.assertions[scratch._branch_key(tenant_id, branch, row["id"])] = Assertion.from_dict(deepcopy(row))
        item = find_intention(engine, tenant_id, row.get("calibration", {}).get("intention_id"))
        if item is not None and item.user_id == source.user_id:
            intention = item.to_dict()
            if row["id"] in previous_ids and item.status == "cancelled":
                intention.update(status="scheduled", cancellation_state=None)
            scratch.intentions[(tenant_id, item.intention_id)] = Intention.from_dict(intention)
            copied_intentions.add(item.intention_id)

    projected = _project_authorized(
        scratch, source, plan=plan, context=context, semantic_proposer=semantic_proposer, semantic_reviewer=semantic_reviewer,
        agent_id=agent_id, session_id=session_id, prior_assertions=None if narrow else assertions,
        preview=_CommitmentPreview(engine, history, include_plan),
    )
    # Export only the proposed records. Scratch transaction times and
    # justification UUIDs do not identify anything in the real ledger.
    report.update(reason=projected["reason"], unresolved=projected["unresolved"])
    if review:
        wanted = set(projected["assertion_ids"])
        report["assertions"] = [item.to_dict() for item in scratch.assertions.values() if item.id in wanted]
        return report
    known = {row.get("justification_id") for row in assertions}
    expected_ids = set()
    for kind, store, key in (("assertions", scratch.assertions, "assertion_ids"), ("relations", scratch.relations, "relation_ids")):
        wanted = set(projected[key])
        for item in store.values():
            if item.id in wanted:
                row = item.to_dict()
                if kind == "assertions":
                    row.pop("transaction_time", None)
                    if row.get("justification_id") not in known:
                        row["justification_id"] = None
                report[kind].append(row)
                expected_ids.add(item.id)
    if projected["intention_ids"] or copied_intentions:
        wanted = set(projected["intention_ids"])
        for item in scratch.list_intentions(tenant_id):
            if item.intention_id in wanted:
                report["intentions"].append(item.to_dict())
            if item.intention_id in copied_intentions and item.status == "cancelled":
                report["cancelled_intention_ids"].append(item.intention_id)
    relations = _scoped_rows(engine, tenant_id, branch, collection="relations", citing=cid)
    for kind, rows in (("assertions", assertions), ("relations", relations)):
        for row in rows:
            if row.get("branch", "main") != branch or cid not in row.get("source_evidence_cids", []):
                continue
            if kind == "assertions":
                if row.get("user_id") != source.user_id or not row.get("calibration", {}).get("source_quote"):
                    continue
                if row.get("source_evidence_cids") != [cid] and not row.get("calibration", {}).get("coreference"):
                    continue
                identifier = _projection_id("assertion", tenant_id, source.user_id, branch, cid,
                                            row["subject"], row["predicate"], row["object"], row.get("scope", {}))
            else:
                identifier = _projection_id("relation", tenant_id, source.user_id, branch, cid,
                                            row["source"], row["predicate"], row["target"])
            if row["id"] == identifier and identifier not in expected_ids:
                report["obsolete_assertion_ids" if kind == "assertions" else "obsolete_relation_ids"].append(identifier)
    for key in ("obsolete_assertion_ids", "obsolete_relation_ids"):
        report[key].sort()
    return report


def reproject_direct_user_memory(engine, tenant_id: str, cid: str, branch: str = "main", **options) -> dict:
    """Apply a versioned preview, retiring only this source's automatic outputs.

    Manual/shared assertions and already superseded user corrections are never
    revived. A durable pending marker permits retries after interruption between
    invalidation and regeneration. Raw evidence is not modified.
    """
    from copy import deepcopy
    from mnemosyne.models import Assertion, Relation

    for option, method in (("semantic_proposer", "propose_memory"), ("semantic_reviewer", "review_memory_entailment")):
        provider = options.get(option)
        if provider is None:
            continue
        def cached(payload, _provider=provider, _method=method, _responses=None, _failures=None):
            key = json.dumps(payload, sort_keys=True)
            if key in _failures:
                raise _failures[key]
            if key not in _responses:
                try:
                    call = getattr(_provider, _method, _provider)
                    _responses[key] = call(payload)
                except Exception as error:
                    _failures[key] = error
                    raise
            return deepcopy(_responses[key])
        from functools import partial
        options[option] = partial(cached, _responses={}, _failures={})
    preview = preview_direct_user_memory(engine, tenant_id, cid, branch, **options)
    source = _projection_source(engine, tenant_id, cid, branch)
    if preview["reason"] == "ineligible_source" or source is None:
        return {"preview": preview, "applied": False, "retired_assertion_ids": [], "retired_relation_ids": []}
    retained = _scoped_rows(engine, tenant_id, branch, citing=cid)
    expected = {row["id"]: row for row in preview["assertions"]}
    changed = set(preview["obsolete_assertion_ids"])
    retired = []
    for row in retained:
        if cid not in row.get("source_evidence_cids", []) or row.get("branch", "main") != branch:
            continue
        if row.get("source_evidence_cids") != [cid] and not row.get("calibration", {}).get("coreference"):
            continue
        replacement = expected.get(row["id"])
        # The UUID contract makes this distinction independent of mutable
        # labels. A manual assertion with the same text remains manual.
        if row["id"] != _projection_id("assertion", tenant_id, source.user_id, branch, cid,
                                      row["subject"], row["predicate"], row["object"], row.get("scope", {})):
            continue
        automatic = row.get("calibration", {}).get("projection_kind") in {None, "direct_user"} and row.get("calibration", {}).get("source_quote")
        if not automatic:
            continue
        pending = row.get("calibration", {}).get("reprojection_pending") == 3
        if replacement and (row["status"] in {"active", "contested"} or pending) and (
            row.get("calibration", {}).get("projection_version", 0) < 3 or row["status"] != replacement["status"] or pending
            or row.get("calibration", {}).get("derivation_version") != replacement.get("calibration", {}).get("derivation_version")
            or row.get("source_evidence_cids") != replacement.get("source_evidence_cids")
            or row["calibration"].get("source_spans") != replacement["calibration"].get("source_spans")
        ):
            changed.add(row["id"])
        if row["id"] not in changed:
            continue
        tombstone = deepcopy(row)
        tombstone["status"] = "retracted"
        tombstone["expired_at"] = utc_now().isoformat()
        tombstone.setdefault("calibration", {})["reprojection_pending"] = 3 if replacement else None
        tombstone["calibration"]["reprojection_reason"] = "source_projection_v3"
        engine.upsert_assertion(Assertion.from_dict(tombstone), branch=branch)
        retired.append(row["id"])
    retired_relations = []
    expected_relations = {row["id"]: row for row in preview["relations"]}
    changed_pairs = {(row["subject"], row["object"]) for row in retained if row["id"] in changed}
    for row in _scoped_rows(engine, tenant_id, branch, collection="relations", citing=cid):
        if cid not in row.get("source_evidence_cids", []) or row.get("branch", "main") != branch:
            continue
        if row["id"] not in preview["obsolete_relation_ids"] and (row["source"], row["target"]) not in changed_pairs:
            continue
        if row["id"] != _projection_id("relation", tenant_id, source.user_id, branch, cid,
                                      row["source"], row["predicate"], row["target"]):
            continue
        tombstone = deepcopy(row)
        # Serving expiry is a repair timestamp, not an invented world-time end.
        tombstone.setdefault("access_policy", {})["expires_at"] = utc_now().isoformat()
        engine.add_relation(Relation.from_dict(tombstone), branch=branch)
        retired_relations.append(row["id"])
    applied = project_direct_user_memory(engine, tenant_id, cid, branch, **options)
    current = _scoped_rows(engine, tenant_id, branch, citing=cid) if retired_relations else []
    for identifier in retired_relations:
        replacement = expected_relations.get(identifier)
        if replacement and any(row.get("user_id") == source.user_id and row["status"] in {"active", "contested"} and row["subject"] == replacement["source"]
                               and row["object"] == replacement["target"] and cid in row.get("source_evidence_cids", []) for row in current):
            engine.add_relation(Relation.from_dict(replacement), branch=branch)
    return {"preview": preview, "applied": True, "projection": applied,
            "retired_assertion_ids": retired, "retired_relation_ids": retired_relations}


_NON_NAME_SURFACES = {"I", "We", "You", "He", "She", "It", "They", "His", "Her", "Its", "Their", "This", "That", "My", "Our", "The"}


def antecedent_dependent_sources(rows, cid: str, branch: str = "main", *, named_only: bool = False) -> list[str]:
    """Own source cids of live facts that cite ``cid`` only as identity proof."""
    sources = []
    for row in rows:
        meta = row.get("calibration", {})
        cids = row.get("source_evidence_cids", [])
        if (row.get("branch", "main") != branch or row.get("status") not in {"active", "contested"}
                or not cids or cids[0] == cid
                or cid not in {span.get("cid") for span in meta.get("antecedent_spans", [])}):
            continue
        surface = str((meta.get("coreference") or {}).get("surface", ""))
        # A pronoun re-read without its antecedent could bind to someone else.
        if named_only and (surface in _NON_NAME_SURFACES or surface not in meta.get("source_quote", "")):
            continue
        sources.append(cids[0])
    return list(dict.fromkeys(sources))


def withdraw_alias_identity(engine, tenant_id: str, alias_row: dict, branch: str = "main", *, reason: str) -> list[str]:
    """Retract a wrong capture-time alias and rebuild the facts that resolved through it."""
    from copy import deepcopy
    from mnemosyne.models import Assertion, Relation

    now = utc_now().isoformat()
    tombstone = deepcopy(alias_row)
    # A wrong link was never true: retracted, not superseded with a valid_to.
    tombstone["status"] = "retracted"
    tombstone["expired_at"] = now
    tombstone.setdefault("calibration", {})["identity_withdrawn"] = {"reason": reason, "at": now}
    engine.upsert_assertion(Assertion.from_dict(tombstone), branch=branch)
    snapshot = engine.export_tenant(tenant_id)
    # The alias graph edge would keep serving the wrong link; expire it the way reprojection retires edges.
    for row in snapshot["relations"]:
        if (row.get("branch", "main") == branch and row.get("predicate") == "entity_alias"
                and (row["source"], row["target"]) == (alias_row["subject"], alias_row["object"])
                and alias_row["source_evidence_cids"][0] in row.get("source_evidence_cids", [])):
            edge = deepcopy(row)
            edge.setdefault("access_policy", {})["expires_at"] = now
            engine.add_relation(Relation.from_dict(edge), branch=branch)
    sources = antecedent_dependent_sources(snapshot["assertions"], alias_row["source_evidence_cids"][0], branch)
    for source_cid in sources:
        reproject_direct_user_memory(engine, tenant_id, source_cid, branch)
    return sources
