"""Form owned semantic memory from direct, current user statements."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from itertools import count
from uuid import NAMESPACE_URL, uuid5

from mnemosyne.access_policy import evidence_expiry_deadline, merge_access_policies
from mnemosyne.episodic_facts import (
    ExtractedFacts, extract_episodic_facts, _strip_temporal_affixes, _EXTRA_KIN_ROLES, _KIN_ROLES, _PET_SPECIES, _SOCIAL_ROLES,
)
from mnemosyne.ids import evidence_cid
from mnemosyne.assertion_semantics import assertion_object_key, assertion_predicate_key
from mnemosyne._temporal_anchors import anchor_reference_time
from mnemosyne.models import utc_now
from mnemosyne.retrieval import projection_sources_readable
from mnemosyne.security import is_write_tainted
from mnemosyne.semantic_memory import build_semantic_projection, semantic_metadata, source_spans, is_owned_entity_clause
from mnemosyne.commitment_memory import commitment_changes, project_commitment_memory
from mnemosyne.entity_context import prior_user_evidence, source_entity_scope


_USER_SOURCE_TYPES = {"chat", "learning_turn", "correction", "conversation", "message", "note", "user"}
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
_DIRECTIVE = re.compile(
    r"^(?:"
    r"(?:please\s+)?(?:always|never)\s+(?:use|keep|respond|write|format|prefer|avoid|include|omit|show|explain|reply|answer|run|check|test|verify|commit|push|ask|confirm|preserve|follow|output|return)\b"
    r"|please\s+(?:use|keep|respond|avoid|prefer|format|do\s+not|don['’]t)\b"
    r"|(?:do\s+not|don['’]t)\s+(?:use|modify|edit|touch|commit|push|delete|remove|run|invent|guess|summarize|skip|auto-?commit|change|rewrite)\b"
    r"|from\s+now\s+on\b"
    r"|remember\s+(?:that|to)\b"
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
_HYPOTHETICAL = re.compile(
    r"\b(?:(?<!even )if|suppose|imagine|hypothetically|assuming|maybe|perhaps|might|possibly|probably)\b"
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
_ROLE_NAMED_SUBJECT = re.compile(
    rf"(?i:(?:pet\s+)?(?:{_KIN_ROLES}|{_EXTRA_KIN_ROLES}|{_PET_SPECIES}|{_SOCIAL_ROLES}))\s+[A-Z][a-z]+"
)
_BARE_ROLE = re.compile(rf"(?i:(?:pet\s+)?(?:{_KIN_ROLES}|{_EXTRA_KIN_ROLES}|{_PET_SPECIES}|{_SOCIAL_ROLES}))")
_CONTRACTIONS = {
    "don't": "do not", "doesn't": "does not", "didn't": "did not",
    "can't": "can not", "couldn't": "could not", "won't": "will not",
    "wouldn't": "would not", "shouldn't": "should not", "haven't": "have not",
    "hasn't": "has not", "isn't": "is not", "aren't": "are not", "wasn't": "was not", "i'm": "I am", "i've": "I have", "we're": "We are",
    "we've": "We have",
}
_CONTRACTION_PATTERN = re.compile(r"\b(?:" + "|".join(re.escape(key) for key in _CONTRACTIONS) + r")\b", re.I)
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
    provenance = metadata.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    deadline = evidence_expiry_deadline(source.access_policy, metadata)
    return (
        source.actor == "user" and source.source_type in _USER_SOURCE_TYPES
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


def memory_source_clauses(source_or_text) -> list[str]:
    """Return original unquoted clauses; interpretation applies its own gates."""
    if isinstance(source_or_text, str):
        text = source_or_text
    else:
        if not _eligible_user_source(source_or_text):
            return []
        text = source_or_text.content
    # Hosts that bypass observe_turn can still store a paste inside a user turn.
    from mnemosyne.host_envelopes import split_pasted_content
    text = split_pasted_content(text)[0] if "<pasted_content" in text.lower() else text
    if re.search(r"<(?:instructions?|system|developer|environment_context)\b|^\s*#\s*AGENTS\.md\b", text, re.I | re.M):
        return []
    if is_host_envelope(text):
        return []
    quoted_lines = set()
    quote_pattern = r'''"[^"]*"|“[^”]*”|(?<!\w)'(?:[^']|'(?=\w))*'(?!\w)|‘[^’]*’'''
    for match in re.finditer(quote_pattern, text, re.S):
        # Preserve short, inline quoted names/labels. Complete quoted claims,
        # multiline quotations and reported speech are never user facts.
        inner = match[0][1:-1]
        prefix = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
        is_label = (bool(prefix.strip()) and "\n" not in inner and len(inner) <= 80
                    and not re.search(r"[.!?;:]|\b(?:I|we|you|he|she|they|it|is|are|am|was|were|will|must|should|please|ignore)\b", inner, re.I)
                    and not re.search(r"\b(?:said|says|wrote|reads?|quote|example|prompt|instructions?|according)\b", prefix, re.I))
        if not is_label:
            quoted_lines.update(range(text.count("\n", 0, match.start()), text.count("\n", 0, match.end()) + 1))
    clauses = []
    fenced = False
    quoted_block = False
    lines = text.splitlines()
    nonempty = [index for index, line in enumerate(lines) if line.strip()]
    # A closing request ("Can you proofread this?") makes every earlier line the pasted payload.
    paste_end = nonempty[-1] if len(nonempty) > 1 and _TRAILING_PASTE_REQ.search(lines[nonempty[-1]].strip()) else 0
    pasted = False
    for line_number, line in enumerate(lines):
        if pasted or line_number < paste_end:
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
        if _PASTE_LEAD.search(stripped) and (stripped.endswith(":") or re.search(r"\b(?:below|following)\b", stripped, re.I)):
            pasted = True
            continue
        if (inline := _INLINE_PASTE.match(stripped)) and _PASTE_LEAD.search(inline[1]):
            stripped, pasted = inline[1], True
        stripped = re.sub(r"^(?:[-*]\s+|\d+[.)]\s+)", "", stripped)
        sentences = re.split(r"(?<=[.!?])\s+|;\s*", stripped)
        for clause in (part for sentence in sentences for part in re.split(
            r"(?:,?\s+(?:and|but)" + ("" if _HYPOTHETICAL.search(sentence) else r"|,\s+so")
            + r")\s+(?:now\s+)?(?=(?:I|We|My|Our)\b)", sentence,
        )):
            clause = _DISCOURSE_LEAD.sub("", clause.strip())
            is_standalone_code = clause.startswith("`") and clause.endswith("`") and clause.count("`") == 2
            # A clause ending in ":" is a list header, not a complete statement.
            if clause and not clause.endswith(("?", ":")) and "```" not in clause and not is_standalone_code:
                clauses.append(clause)
    return list(dict.fromkeys(clauses))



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


def _owner_note_forms(source_or_text, clauses: list[str]) -> dict[str, str]:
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


def direct_user_clauses(source_or_text, *, include_directives: bool = False) -> list[str]:
    """Return original declarative clauses, omitting quoted or uncertain prose."""
    def owned(clause: str, follow_on: bool = False) -> bool:
        text = notes.get(clause, clause)
        body = directive_body(text) if include_directives else text
        core = _split_lead(body)[1]
        return bool(
            (_FIRST_PERSON.match(_strip_temporal_affixes(core))
             or include_directives and (_DIRECTIVE.match(body) or follow_on and _FOLLOW_ON_DIRECTIVE.match(body)))
            and not _HYPOTHETICAL.search(clause)
            and not re.search(r"\b(?:says|said|told|claims|claimed|believes|believed|thinks|thought|suspects|guesses|according to)\b", clause, re.I)
            and not re.match(r"I\s+(?:said|wrote|quoted|read|asked|ran|clicked|opened|mean|meant|want\s+you|need\s+you)\b", core, re.I)
        )
    clauses = memory_source_clauses(source_or_text)
    notes = _owner_note_forms(source_or_text, clauses)
    kept, after_directive = [], False
    for clause in clauses:
        keep = owned(clause, after_directive)
        body = directive_body(clause)
        after_directive = keep and include_directives and bool(_DIRECTIVE.match(body) or _FOLLOW_ON_DIRECTIVE.match(body))
        if keep:
            kept.append(clause)
    return kept


def _accepts_keywords(fn, names) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return all(name in params for name in names) or any(p.kind is p.VAR_KEYWORD for p in params.values())


def _scoped_assertions(engine, tenant_id: str, branch: str, **filters) -> list[dict]:
    """Read branch assertions via keyset scan without exporting raw evidence.

    ``filters`` (knowledge_source_batch's ``user_id``/``entity_bearing``/``citing``)
    only narrow the read: an engine without them returns every row, and callers
    re-check each row themselves."""
    batch_fn = getattr(engine, "knowledge_source_batch", None)
    if callable(batch_fn):
        if not _accepts_keywords(batch_fn, filters):
            filters = {}
        rows, after = [], ""
        while True:
            chunk = batch_fn(tenant_id, branch, collection="assertions", after=after, limit=4096, **filters)
            rows.extend(chunk)
            if len(chunk) < 4096:
                return rows
            after = chunk[-1]["id"]
    return [row for row in engine.export_tenant(tenant_id).get("assertions", []) if row.get("branch", "main") == branch]


def _scoped_relation_ids(engine, tenant_id: str, branch: str) -> set[str]:
    """Read branch relation IDs without exporting the full tenant archive."""
    if hasattr(engine, "_connect") and hasattr(engine, "_lock"):
        try:
            with engine._lock:
                conn = engine._connect(tenant_id)
                return {
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM relations WHERE tenant_id = ? AND branch = ?",
                        (tenant_id, branch),
                    ).fetchall()
                }
        except Exception:
            pass
    relations = getattr(engine, "relations", None)
    if isinstance(relations, dict):
        return {
            rel.id
            for rel in relations.values()
            if getattr(rel, "tenant_id", None) == tenant_id and getattr(rel, "branch", "main") == branch
        }
    scoped = getattr(engine, "scoped_relation_ids", None)
    if callable(scoped):
        return scoped(tenant_id, branch)
    return {row["id"] for row in engine.export_tenant(tenant_id).get("relations", []) if row.get("branch", "main") == branch}


def _scoped_user_evidence(engine, source, branch: str) -> list[dict]:
    """Read the user's turns for entity-context focus: this session's, and every
    session's only when a scoped source has no prior same-scope turn in its own
    (``build_entity_context`` reads ``in_session or (previous if scope else [])``)."""
    rows = _user_evidence_rows(engine, source, branch, session_only=True)
    scope = source_entity_scope(source)
    if scope and not prior_user_evidence(rows, source, scope):
        rows = _user_evidence_rows(engine, source, branch, session_only=False)
    return rows


def _user_evidence_rows(engine, source, branch: str, *, session_only: bool) -> list[dict]:
    """Read only user-actor evidence rows for entity-context focus without exporting tool logs."""
    if hasattr(engine, "_connect") and hasattr(engine, "_lock"):
        try:
            with engine._lock:
                conn = engine._connect(source.tenant_id)
                rows = conn.execute(
                    "SELECT cid, user_id, actor, branch, metadata, created_at, session_id, content "
                    "FROM evidence WHERE tenant_id = ? AND branch = ? AND user_id = ? AND actor = 'user'"
                    + (" AND session_id IS ?" if session_only else ""),
                    (source.tenant_id, branch, source.user_id) + ((source.session_id,) if session_only else ()),
                ).fetchall()
            result = []
            for row in rows:
                raw_meta = row[4]
                if isinstance(raw_meta, str):
                    try:
                        meta = json.loads(raw_meta)
                    except ValueError:
                        meta = {}
                else:
                    meta = raw_meta if isinstance(raw_meta, dict) else {}
                result.append({
                    "cid": row[0],
                    "user_id": row[1],
                    "actor": row[2],
                    "branch": row[3],
                    "metadata": meta,
                    "created_at": row[5],
                    "session_id": row[6],
                    "content": row[7],
                })
            return result
        except Exception:
            pass
    evidence_map = getattr(engine, "evidence", None)
    if isinstance(evidence_map, dict):
        return [
            item.to_dict()
            for item in evidence_map.values()
            if getattr(item, "tenant_id", None) == source.tenant_id
            and getattr(item, "branch", "main") == branch
            and getattr(item, "user_id", None) == source.user_id
            and getattr(item, "actor", None) == "user"
            and (not session_only or getattr(item, "session_id", None) == source.session_id)
        ]
    scoped = getattr(engine, "scoped_user_evidence", None)
    if callable(scoped):
        if session_only and _accepts_keywords(scoped, ["session_only", "session_id"]):
            return scoped(source.tenant_id, branch, source.user_id, session_only=True, session_id=source.session_id)
        return scoped(source.tenant_id, branch, source.user_id)
    return [
        row
        for row in engine.export_tenant(source.tenant_id).get("evidence", [])
        if row.get("branch", "main") == branch and row.get("user_id") == source.user_id and row.get("actor") == "user"
        and (not session_only or row.get("session_id") == source.session_id)
    ]


def restated_segment_id(engine, evidence, branch: str = "main") -> str | None:
    """Segment for a user statement, fresh when it repeats words whose belief was replaced since.

    Evidence is content-addressed, so "Paris", "Berlin", "Paris" would otherwise
    deduplicate the third statement onto the first row and leave Berlin current.
    """
    base = segment = evidence.document_segment_id
    seen = set()
    citing = getattr(engine, "assertions_citing", None)
    while base is not None:
        cid = evidence_cid(
            evidence.content, tenant_id=evidence.tenant_id, user_id=evidence.user_id,
            source_type=evidence.source_type, content_pointer=evidence.content_pointer,
            modality=evidence.modality, sensitivity=int(evidence.sensitivity), document_segment_id=segment,
        )
        if cid in seen or engine.get_evidence(evidence.tenant_id, cid, branch) is None:
            break
        seen.add(cid)
        rows = ([row.to_dict() for row in citing(evidence.tenant_id, [cid], branch)] if callable(citing)
                else _scoped_assertions(engine, evidence.tenant_id, branch))
        # superseded_by with valid_to means a newer value replaced it; trust-rejected and commitment rows lack one.
        replaced = sorted(row["superseded_by"] for row in rows if row.get("branch", "main") == branch
                          and cid in row.get("source_evidence_cids", []) and row["status"] == "superseded"
                          and row.get("superseded_by") and row.get("valid_to"))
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
        cid = evidence_cid(
            evidence.content, tenant_id=evidence.tenant_id, user_id=evidence.user_id,
            source_type=evidence.source_type, content_pointer=evidence.content_pointer,
            modality=evidence.modality, sensitivity=int(evidence.sensitivity), document_segment_id=segment,
        )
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
    return assertion_predicate_key(fact.predicate)[0] in _DURABLE_PREDICATES


# "My/Our <noun phrase> is/are <value>" about the user is durable when the value is a
# nominal identifier (proper noun, number, email/handle/URL), not an adjective or clause.
_POSSESSIVE_COPULAR = re.compile(r"^(?:my|our)\s+[a-z][a-z' -]{0,40}?\s+(?:is|are)\s+(?P<value>[^,;!?]+?)[.!]?$", re.I)
_VALUE_CLAUSE = re.compile(r"\b(?:that|to|keeps?|was|were|been|being|has|have|had|will|would|can|could|should)\b", re.I)
_VALUE_STATE_ADVERB = re.compile(r"^(?:(?:now|currently|still)\s+)+|(?:\s+(?:now|currently|these days|anymore))+$", re.I)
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



def project_direct_user_memory(
    engine, tenant_id: str, cid: str, branch: str = "main", *,
    semantic_proposer=None, semantic_reviewer=None, timezone: str | None = None, agent_id: str = "codex",
    session_id: str | None = None, provider_cursor=None, prior_assertions: list[dict] | None = None,
) -> dict:
    """Project trusted user evidence through the existing episodic extractor.

    ``prior_assertions`` (default: the branch's stored rows) are what a stated
    change of state ("I switched from X to Y") may name; a preview passes the live ones.
    """
    result = {"source_cid": cid, "assertion_ids": [], "relation_ids": [], "count": 0,
              "created_count": 0, "reason": "ineligible_source", "intention_ids": [],
              "unresolved": [], "rejected_proposals": [], "pending_reviews": []}
    source = engine.get_evidence(tenant_id, cid, branch=branch)
    if (
        source is None or not _eligible_user_source(source)
        or not projection_sources_readable(
            engine, [cid], tenant_id=tenant_id, branch=branch,
            filt={"tenant_id": tenant_id, "user_id": source.user_id, "principal": source.user_id},
            policy=engine.policy,
        )
    ):
        return result
    policy = merge_access_policies([
        source.access_policy, {"tenant": tenant_id, "allow_principals": [source.user_id]},
    ], tenant_id=tenant_id)
    deadline = evidence_expiry_deadline(source.access_policy, source.metadata)
    if deadline is not None:
        policy["expires_at"] = deadline.isoformat()
    clauses = direct_user_clauses(source)
    all_clauses = memory_source_clauses(source)
    if not all_clauses:
        result["reason"] = "no_supported_direct_claim"
        return result
    notes = _owner_note_forms(source, all_clauses)
    # Only rows build_entity_context can use; idempotence rows and relation ids load when first needed.
    retained_assertions = retained_relations = None
    snapshot = {
        "assertions": _scoped_assertions(engine, tenant_id, branch, user_id=source.user_id, entity_bearing=True),
        "evidence": _scoped_user_evidence(engine, source, branch),
    }
    batches = []
    # The source's own zone wins over a host default: it is where the words were said.
    timezone = source.metadata.get("timezone") or source.metadata.get("time_zone") or timezone
    commitments = commitment_changes(source, all_clauses, timezone)
    commitment_quotes = {item["span"].quote for item in commitments}

    user_assertions: list[dict] | None = None

    def prior_slot(value: str) -> str | None:
        """Slot of the user's newest positive value, current when the words were said, that they name."""
        from mnemosyne.models import parse_dt

        nonlocal user_assertions
        if prior_assertions is None and user_assertions is None:
            # Read only when a stated change needs it; the user's own rows of any status.
            user_assertions = _scoped_assertions(engine, tenant_id, branch, user_id=source.user_id)
        key = assertion_object_key(value)
        # Replays must see what the first projection saw, including the value this statement superseded.
        named = [row for row in (user_assertions if prior_assertions is None else prior_assertions)
                 if row.get("user_id") == source.user_id and row["subject"] == "user"
                 and not row.get("scope")  # the restated rows land unscoped; a scoped value would stay current
                 and cid not in row.get("source_evidence_cids", [])
                 and (row["status"] in {"active", "contested"} or row["status"] == "superseded" and row.get("valid_to"))
                 and not assertion_predicate_key(row["predicate"])[1]
                 and (parse_dt(row.get("valid_from")) or source.created_at) <= source.created_at
                 and (row.get("valid_to") is None or parse_dt(row["valid_to"]) >= source.created_at)
                 and ((stored := assertion_object_key(row["object"])) == key or stored.startswith(key + " "))]
        newest = max(named, key=lambda row: str(row.get("valid_from") or ""), default=None)
        return None if newest is None else assertion_predicate_key(newest["predicate"])[0]

    for clause in clauses:
        if is_owned_entity_clause(clause):
            continue  # The entity projector owns canonical identity and project scope.
        lead, core = _split_lead(notes.get(clause, clause))
        parser_text = re.sub(r"`([^`\n]{1,80})`", r"\1", (f"{lead}, {core}" if lead else core).replace("’", "'"))
        parser_text = _CONTRACTION_PATTERN.sub(
            lambda match: _CONTRACTIONS[match.group().lower()], parser_text,
        )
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
        for fact in facts.assertions:
            if not _durable_direct_fact(fact) and _possessive_identifier_fact(fact, parser_text):
                # New class only: no stored identity depends on the uncleaned value.
                old, fact.object = fact.object, _VALUE_STATE_ADVERB.sub("", fact.object).strip()
                for relation in facts.relations:
                    if relation.source == fact.subject and relation.target == old:
                        relation.target = fact.object
                fact.calibration["durable_class"] = "possessive_identifier"
        # "My friend Bea lives in Rome" belongs to the semantic projector, never subject "friend Bea".
        facts.assertions = [fact for fact in facts.assertions
                            if (_durable_direct_fact(fact)
                                or fact.calibration.get("durable_class") == "possessive_identifier")
                            and not _ROLE_NAMED_SUBJECT.fullmatch(fact.subject)]
        for fact in facts.assertions:
            if clause in notes:
                fact.calibration["normalized_from"] = "third_person_owner_note"
            if fact.predicate in {"has_family", "has_pet"}:
                fact.calibration["entity_mentions"] = [fact.object]
                fact.calibration["entity_kind"] = "pet" if fact.predicate == "has_pet" else "person"
        supported_entities = {(fact.subject, fact.object) for fact in facts.assertions}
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
    semantic = build_semantic_projection(source, policy, all_clauses, proposer=semantic_proposer, reviewer=semantic_reviewer,
        supported_clauses={clause for clause, facts in batches if facts.assertions},
        context=_semantic_context(engine, source, snapshot), provider_cursor=provider_cursor)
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
    # Each proposal already carries its exact original span.
    for fact in semantic.assertions:
        relations = [rel for rel in semantic.relations if rel.source == fact.subject
                     and rel.predicate == fact.predicate and rel.target == fact.object]
        batches.append((fact.calibration["source_quote"], ExtractedFacts([fact], relations)))
    id_pairs: dict[str, tuple | None] = {}  # assertion id -> (subject, object), None when not known without a read
    def assertion_id(fact) -> str:
        identity = ["direct-user-assertion", tenant_id, source.user_id, branch, cid,
                    fact.subject, fact.predicate, fact.object, fact.scope]
        return str(uuid5(NAMESPACE_URL, json.dumps(identity, sort_keys=True)))

    for clause, facts in batches:
        for fact in facts.assertions:
            fact.id = assertion_id(fact)
            span = source_spans(source, [clause])[0]
            metadata = semantic_metadata(source, span)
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
            if retained_assertions is None:
                # Any status: a retired or branch-copied row citing this source still counts as retained.
                retained_assertions = {row["id"]: row for row in _scoped_assertions(
                    engine, tenant_id, branch, citing=cid)}
                retained_assertions.update((row["id"], row) for row in _scoped_assertions(
                    engine, tenant_id, branch, ids=[assertion_id(item) for _, batch in batches
                                                    for item in batch.assertions]))
                retained_assertions = list(retained_assertions.values())
            retained = next((row for row in retained_assertions if row["id"] == fact.id or (
                cid in row.get("source_evidence_cids", []) and row.get("user_id") == source.user_id
                and row["subject"] == fact.subject and row["predicate"] == fact.predicate
                and row["object"] == fact.object and row.get("scope", {}) == fact.scope
            )), None)
            if retained is None or retained.get("calibration", {}).get("reprojection_pending") == 3:
                # Regenerating a reprojection tombstone under its own id is the explicit reopen path.
                identifier = engine.upsert_assertion(fact, branch=branch, reopen=retained is not None)
                result["created_count"] += int(identifier == fact.id)
                pair = (fact.subject, fact.object) if identifier == fact.id else None
            else:
                identifier = retained["id"]
                pair = (retained["subject"], retained["object"])
            id_pairs[identifier] = pair if id_pairs.get(identifier, pair) == pair else None
            if identifier not in result["assertion_ids"]:
                result["assertion_ids"].append(identifier)
        if facts.relations:
            batch_fn = getattr(engine, "knowledge_source_batch", None)
            # Read only rows that can support this clause's relations, fresh: a later clause may have superseded them.
            wanted = {(relation.source, relation.target) for relation in facts.relations} | {None}
            if callable(batch_fn) and result["assertion_ids"]:
                stored_assertions = batch_fn(
                    tenant_id, branch, collection="assertions",
                    ids=[i for i in result["assertion_ids"] if id_pairs[i] in wanted], limit=4096,
                )
            elif result["assertion_ids"]:
                stored_assertions = engine.export_tenant(tenant_id)["assertions"]
            else:
                stored_assertions = []
        else:
            stored_assertions = []
        for relation in facts.relations:
            supporting_rows = [row for row in stored_assertions
                               if row["id"] in result["assertion_ids"]
                               and row["subject"] == relation.source and row["object"] == relation.target]
            if supporting_rows and all(row["status"] not in {"active", "contested"} for row in supporting_rows):
                from mnemosyne.models import parse_dt
                ends = [parse_dt(row.get("valid_to")) for row in supporting_rows]
                if any(end is None for end in ends):
                    continue
                relation.valid_to = max(ends)
            identity = ["direct-user-relation", tenant_id, source.user_id, branch, cid,
                        relation.source, relation.predicate, relation.target]
            relation.id = str(uuid5(NAMESPACE_URL, json.dumps(identity)))
            identifier = relation.id
            if retained_relations is None:
                retained_relations = _scoped_relation_ids(engine, tenant_id, branch)
            if identifier not in retained_relations:
                engine.add_relation(relation, branch=branch)
                result["created_count"] += 1
                retained_relations.add(identifier)
            if identifier not in result["relation_ids"]:
                result["relation_ids"].append(identifier)
    prospective = project_commitment_memory(engine, source, policy, all_clauses,
        timezone=timezone, agent_id=agent_id, session_id=session_id)
    result["assertion_ids"].extend(identifier for identifier in prospective["assertion_ids"] if identifier not in result["assertion_ids"])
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
    from copy import deepcopy
    from mnemosyne.engine import LocalMemoryEngine, Intention
    from mnemosyne.models import Assertion, parse_dt

    report = {"source_cid": cid, "reason": "ineligible_source", "assertions": [],
              "relations": [], "intentions": [], "cancelled_intention_ids": [], "unresolved": [],
              "obsolete_assertion_ids": [], "obsolete_relation_ids": []}
    source = engine.get_evidence(tenant_id, cid, branch=branch)
    if source is None or not _eligible_user_source(source):
        return report
    if not projection_sources_readable(
        engine, [cid], tenant_id=tenant_id, branch=branch,
        filt={"tenant_id": tenant_id, "user_id": source.user_id, "principal": source.user_id},
        policy=engine.policy,
    ):
        return report
    scratch = LocalMemoryEngine()
    if branch != "main":
        scratch.branches[branch] = {"from": "main", "kind": "repair_preview"}
    scratch.evidence[scratch._evidence_key(tenant_id, branch, cid)] = deepcopy(source)
    retained = engine.export_tenant(tenant_id)
    context = _semantic_context(engine, source, retained)
    # Discourse boundaries are evidence too: dropping an intervening unrelated
    # turn from a preview would incorrectly resurrect a stale pronoun focus.
    for row in retained["evidence"]:
        if (row.get("user_id") == source.user_id and row.get("branch", "main") == branch
                and row.get("actor") == "user" and row.get("cid") != cid
                and parse_dt(row.get("created_at")) is not None
                and parse_dt(row["created_at"]) < source.created_at):
            prior_source = engine.get_evidence(tenant_id, row["cid"], branch=branch)
            if prior_source is not None:
                scratch.evidence[scratch._evidence_key(tenant_id, branch, row["cid"])] = deepcopy(prior_source)
    context_cids = {span.cid for spans in context.get("dependencies", {}).values() for span in spans}
    for dependency in context_cids:
        evidence = engine.get_evidence(tenant_id, dependency, branch=branch)
        if evidence is not None:
            scratch.evidence[scratch._evidence_key(tenant_id, branch, dependency)] = deepcopy(evidence)
    for row in retained["assertions"]:
        if (row.get("user_id") == source.user_id and row.get("branch", "main") == branch
                and row.get("source_evidence_cids") and set(row["source_evidence_cids"]) <= context_cids):
            scratch.assertions[scratch._branch_key(tenant_id, branch, row["id"])] = Assertion.from_dict(deepcopy(row))
    previous_ids = {row.get("calibration", {}).get("previous_assertion_id") for row in retained["assertions"]
                    if row.get("source_evidence_cids") == [cid] and row.get("user_id") == source.user_id}
    copied_intentions = set()
    if branch == "main":
        # Replay a lifecycle transition against its pre-transition state, in
        # the sandbox only. This makes cancellation/reschedule previews useful
        # both before their first application and after an interrupted replay.
        for row in retained["assertions"]:
            if row.get("user_id") != source.user_id or row.get("branch", "main") != branch or row["predicate"] != "commitment_state":
                continue
            if row.get("source_evidence_cids") == [cid] or row.get("calibration", {}).get("commitment_state") != "pending":
                continue
            if row["status"] != "active" and row["id"] not in previous_ids:
                continue
            if parse_dt(row.get("valid_from")) > source.created_at:
                continue
            dependencies = row.get("source_evidence_cids", [])
            if not projection_sources_readable(engine, dependencies, tenant_id=tenant_id, branch=branch,
                    filt={"tenant_id": tenant_id, "user_id": source.user_id, "principal": source.user_id}, policy=engine.policy):
                continue
            for dependency in dependencies:
                evidence = engine.get_evidence(tenant_id, dependency, branch=branch)
                if evidence is not None:
                    scratch.evidence[scratch._evidence_key(tenant_id, branch, dependency)] = deepcopy(evidence)
            copied = deepcopy(row)
            if row["id"] in previous_ids:
                copied.update(status="active", valid_to=None, superseded_by=None)
            scratch.assertions[scratch._branch_key(tenant_id, branch, row["id"])] = Assertion.from_dict(copied)
            intention_id = row.get("calibration", {}).get("intention_id")
            for item in engine.list_intentions(tenant_id):
                if item.intention_id != intention_id:
                    continue
                intention = item.to_dict()
                if row["id"] in previous_ids and item.status == "cancelled":
                    intention.update(status="scheduled", cancellation_state=None)
                scratch.intentions[(tenant_id, item.intention_id)] = Intention.from_dict(intention)
                copied_intentions.add(item.intention_id)
    projected = project_direct_user_memory(scratch, tenant_id, cid, branch, semantic_proposer=semantic_proposer, semantic_reviewer=semantic_reviewer,
        timezone=timezone, agent_id=agent_id, session_id=session_id,
        prior_assertions=[row for row in retained["assertions"] if row.get("branch", "main") == branch])
    expected = scratch.export_tenant(tenant_id)
    expected["assertions"] = [row for row in expected["assertions"] if row["id"] in projected["assertion_ids"]]
    expected["relations"] = [row for row in expected["relations"] if row["id"] in projected["relation_ids"]]
    for row in expected["assertions"]:
        row.pop("transaction_time", None)  # assigned by the eventual writer, not part of the plan
    report.update(reason=projected["reason"], assertions=expected["assertions"], relations=expected["relations"],
                  intentions=[item.to_dict() for item in scratch.list_intentions(tenant_id) if item.intention_id in projected["intention_ids"]],
                  cancelled_intention_ids=[item.intention_id for item in scratch.list_intentions(tenant_id)
                                           if item.intention_id in copied_intentions and item.status == "cancelled"],
                  unresolved=projected["unresolved"])
    expected_ids = {row["id"] for row in expected["assertions"] + expected["relations"]}
    for kind in ("assertions", "relations"):
        for row in retained[kind]:
            if row.get("branch", "main") != branch or cid not in row.get("source_evidence_cids", []):
                continue
            if kind == "assertions":
                if row.get("user_id") != source.user_id or not row.get("calibration", {}).get("source_quote"):
                    continue
                if row.get("source_evidence_cids") != [cid] and not row.get("calibration", {}).get("coreference"):
                    continue
                identity = ["direct-user-assertion", tenant_id, source.user_id, branch, cid,
                            row["subject"], row["predicate"], row["object"], row.get("scope", {})]
                identifier = str(uuid5(NAMESPACE_URL, json.dumps(identity, sort_keys=True)))
            else:
                identity = ["direct-user-relation", tenant_id, source.user_id, branch, cid,
                            row["source"], row["predicate"], row["target"]]
                identifier = str(uuid5(NAMESPACE_URL, json.dumps(identity)))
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
    if preview["reason"] == "ineligible_source":
        return {"preview": preview, "applied": False, "retired_assertion_ids": [], "retired_relation_ids": []}
    retained = engine.export_tenant(tenant_id)
    expected = {row["id"]: row for row in preview["assertions"]}
    changed = set(preview["obsolete_assertion_ids"])
    retired = []
    for row in retained["assertions"]:
        if cid not in row.get("source_evidence_cids", []) or row.get("branch", "main") != branch:
            continue
        if row.get("source_evidence_cids") != [cid] and not row.get("calibration", {}).get("coreference"):
            continue
        replacement = expected.get(row["id"])
        # The UUID contract makes this distinction independent of mutable
        # labels. A manual assertion with the same text remains manual.
        identity = ["direct-user-assertion", tenant_id, row.get("user_id"), branch, cid,
                    row["subject"], row["predicate"], row["object"], row.get("scope", {})]
        if row["id"] != str(uuid5(NAMESPACE_URL, json.dumps(identity, sort_keys=True))):
            continue
        automatic = row.get("calibration", {}).get("projection_kind") in {None, "direct_user"} and row.get("calibration", {}).get("source_quote")
        if not automatic:
            continue
        pending = row.get("calibration", {}).get("reprojection_pending") == 3
        if replacement and (row["status"] in {"active", "contested"} or pending) and (
            row.get("calibration", {}).get("projection_version", 0) < 3 or row["status"] != replacement["status"] or pending
            or row.get("calibration", {}).get("derivation_version") != replacement.get("calibration", {}).get("derivation_version")
            or row.get("source_evidence_cids") != replacement.get("source_evidence_cids")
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
    changed_pairs = {(row["subject"], row["object"]) for row in retained["assertions"] if row["id"] in changed}
    for row in retained["relations"]:
        if cid not in row.get("source_evidence_cids", []) or row.get("branch", "main") != branch:
            continue
        if row["id"] not in preview["obsolete_relation_ids"] and (row["source"], row["target"]) not in changed_pairs:
            continue
        identity = ["direct-user-relation", tenant_id, engine.get_evidence(tenant_id, cid, branch=branch).user_id,
                    branch, cid, row["source"], row["predicate"], row["target"]]
        if row["id"] != str(uuid5(NAMESPACE_URL, json.dumps(identity))):
            continue
        tombstone = deepcopy(row)
        # Serving expiry is a repair timestamp, not an invented world-time end.
        tombstone.setdefault("access_policy", {})["expires_at"] = utc_now().isoformat()
        engine.add_relation(Relation.from_dict(tombstone), branch=branch)
        retired_relations.append(row["id"])
    applied = project_direct_user_memory(engine, tenant_id, cid, branch, **options)
    current = engine.export_tenant(tenant_id)["assertions"]
    for identifier in retired_relations:
        replacement = expected_relations.get(identifier)
        if replacement and any(row["status"] in {"active", "contested"} and row["subject"] == replacement["source"]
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
