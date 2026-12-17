"""Dynamic premise-consistency and counterfactual verifier for conversational memory.

Deconstructs query presuppositions (currently roles/titles) and verifies them
against episodic facts, entity state trajectories, and authorized evidence.

When a premise contradicts episodic reality or is entirely ungrounded,
it surfaces an unanswerability signal and formats a calibrated clean
abstention without confabulation or hedging.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal

from mnemosyne.text import _word_in
from mnemosyne._temporal_anchors import (
    _past_forms,
    _WEEKDAY_NIGHT_TITLE_FOLLOWS,
    _TEMPORAL_INTERVENING_MODS,
    _MONTH_MAP,
    resolve_inline_temporal_expressions,
)
from mnemosyne.episodic_facts import (
    DistilledFact,
    EntityAttributeTrajectory,
    EpisodicUserDigest,
)
from mnemosyne.event_ledger import _user_ranges
from mnemosyne.models import Assertion

MismatchType = Literal[
    "missing_entity",
    "entity_conflict",
    "role_title_conflict",
    "location_conflict",
    "temporal_event_conflict",
    "counterfactual_comparison",
]


@dataclass(frozen=True, slots=True)
class PremiseMismatch:
    """A detected contradiction or ungrounded presupposition in a user query."""

    mismatch_type: MismatchType
    query_premise: str
    factual_grounding: str | None
    confidence: float
    candidate_unanswerability_signal: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PremiseVerificationResult:
    """The outcome of verifying query presuppositions against episodic memory."""

    is_consistent: bool
    abstention_recommended: bool
    mismatches: tuple[PremiseMismatch, ...]
    clean_abstention_text: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Regular expressions for presupposition deconstruction
_ROLE_TITLE_RE = re.compile(
    r"\b(?:role|position|job|title|promot(?:ed|ion)\s+to|promotion|working\s+as|hired\s+as|serving\s+as|lead\s+as)"
    r"\s+(?:as\s+)?(?:a\s+|an\s+|the\s+)?"
    r"(?P<title>[A-Za-z][A-Za-z0-9/&-]{1,25}(?:\s+[A-Za-z][A-Za-z0-9/&-]{1,25}){0,4}?)"
    r"(?:\?|,|\.|;|\s+(?:how|when|where|what|who|which|in\s+my|at|for|since|after|before|recently|last|this|and|but)\b|$)",
    re.IGNORECASE,
)
_QUOTED_PREMISE_RE = re.compile(
    r"""(?:\b(?:named|called|titled|entitled|book|movie|show|course|project|podcast|album|song|game|paper|article)\s+)?["“](?P<quoted>[A-Z0-9][^"”]{3,60})["”]"""
)

_TEMPORAL_WORDS_LOWER = frozenset(
    {
        "january", "february", "march", "april", "may", "june", "july",
        "august", "september", "october", "november", "december",
        "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
        "mon", "tue", "wed", "thu", "fri", "sat", "sun",
        "spring", "summer", "autumn", "fall", "winter",
        "today", "yesterday", "tomorrow",
    }
)
_SENTENCE_LEAD_CAP_SKIP = frozenset(
    {
        "what", "which", "who", "whom", "whose", "when", "where", "why", "how",
        "did", "does", "do", "is", "are", "was", "were", "can", "could",
        "would", "should", "have", "has", "had", "may", "might", "will",
        "the", "a", "an", "my", "our", "your", "his", "her", "their",
        "in", "on", "at", "for", "to", "from", "by", "with", "during",
        "before", "after", "since", "until", "if", "i", "user", "assistant",
        "between", "among", "whether", "either", "neither", "both",
        "unlike", "besides", "despite", "regarding", "concerning", "versus",
    }
)
_UNQUOTED_LEAD_VERB_SKIP = frozenset(
    {
        "ask", "check", "compare", "comparing", "describe", "explain",
        "list", "recall", "remember", "summarize", "tell", "verify",
    }
)
_RECALL_LEAD_VERBS = _UNQUOTED_LEAD_VERB_SKIP | {
    "remind", "show", "find", "give", "name", "identify", "count", "confirm", "say",
}
_SEGMENT_SPLIT = frozenset({"and", "or", "for", "to"})
_ENTITY_PREPOSITIONS = frozenset({"in", "on", "for", "to", "at", "by"})


def _is_instruction(query: str) -> bool:
    # Presupposition checks apply to questions and recall requests, not to tasks that introduce new artifacts.
    if "?" in query:
        return False
    words = [w.lower() for w in re.findall(r"[A-Za-z']+", query)]
    if words[:1] == ["please"]:
        words = words[1:]
    return bool(words) and not _word_in(words[0], _SENTENCE_LEAD_CAP_SKIP, _RECALL_LEAD_VERBS, ('am',))

_TEMPORAL_MODIFIER_PREFIXES = frozenset(
    {"last", "next", "this", "every", "each", "past", "previous", "following", "coming"}
)
_WEEKDAYS_AND_UNITS_LOWER = frozenset(
    {
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
        "mon", "tue", "wed", "thu", "fri", "sat", "sun",
        "week", "weeks", "weekend", "weekends", "month", "months", "year", "years",
        "morning", "mornings", "afternoon", "afternoons", "evening", "evenings",
        "night", "nights", "day", "days", "hour", "hours",
        "today", "yesterday", "tomorrow",
    }
)
_TEMPORAL_PREP_SKIP = frozenset(
    {"on", "in", "at", "by", "until", "before", "after", "since", "during", "for"}
)
_DAY_PARTS_LOWER = frozenset({"morning", "afternoon", "evening", "night"})
_FULL_WEEKDAYS_OR_DEICTIC_LOWER = frozenset(
    {
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "today",
        "yesterday", "tomorrow",
    }
)
_ABBR_WEEKDAYS_LOWER = frozenset({"mon", "tue", "wed", "thu", "fri", "sat", "sun"})
_COMMON_NON_ANCHOR_WORDS = frozenset(
    {
        "about", "after", "also", "been", "before", "being", "between", "both",
        "could", "does", "doing", "done", "during", "each", "either", "even",
        "every", "first", "from", "have", "having", "here", "into", "just",
        "last", "later", "less", "many", "more", "most", "much", "near",
        "never", "next", "night", "nights", "only", "other", "over", "same",
        "should", "since", "some", "such", "than", "that", "their", "them",
        "then", "there", "these", "they", "this", "those", "through", "time",
        "times", "under", "until", "very", "want", "wanted", "were", "what",
        "when", "where", "which", "while", "with", "would", "year", "years",
        "your",
    }
)
_ENTITY_OPT_MODIFIERS = frozenset({"pet", "little", "young", "old", "new", "favorite", "dear", "sweet"})
_COMPARATIVE_CHOICE_CUES = frozenset(
    {
        "first", "earlier", "later", "before", "after", "older", "younger",
        "faster", "slower", "higher", "lower", "more", "less", "better",
        "worse", "longer", "shorter", "sooner", "firstly",
    }
)
_TITLE_CONNECTORS = frozenset({"of", "the", "and", "in", "on", "for", "to", "at", "by", "a", "an", "de", "la", "el"})
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_DAY_YEAR_RE = re.compile(
    r"\b(?P<mon>january|february|march|april|may|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?\s+"
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,\s*|\s+(?!(?:19|20)\d{2}\s+(?-i:[a-z])))(?P<year>(?:19|20)\d{2})\b",
    re.IGNORECASE,
)
_DAY_MONTH_YEAR_RE = re.compile(
    r"\b(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+"
    r"(?P<mon>january|february|march|april|may|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?(?:,\s*|\s+(?!(?:19|20)\d{2}\s+(?-i:[a-z])))(?P<year>(?:19|20)\d{2})\b",
    re.IGNORECASE,
)
_MONTH_YEAR_RE = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\s+(\d{4})\b",
    re.IGNORECASE,
)
_STANDALONE_YEAR_RE = re.compile(r"\b(?:in|during|from|since|by)\s+(\d{4})\b", re.IGNORECASE)
_LOC_PHRASE_RE = re.compile(
    r"\b(?P<anchor>[A-Za-z][a-z]{2,})\s+(?P<prep>in|at|near|to|from)\s+"
    r"(?P<loc>[A-Z][A-Za-z0-9'-]+(?:\s+[A-Z][A-Za-z0-9'-]+){0,2})\b"
)
_LOC_MOTION_TRAVEL_ANCHORS = frozenset(
    {
        "arrive", "arrived", "arriving", "arriv",
        "bus", "commute", "commuted", "commuting", "commut",
        "came", "come", "coming", "com",
        "depart", "departed", "departing",
        "drive", "driving", "driv", "driven", "drove",
        "flew", "flight", "flown", "fly", "flying",
        "go", "going", "gone", "went",
        "head", "headed", "heading",
        "hike", "hiked", "hiking", "hik",
        "journey", "land", "landed", "landing",
        "move", "moved", "moving", "mov",
        "relocate", "relocated", "relocating", "relocat",
        "return", "returned", "returning",
        "ride", "riding", "rid", "rode",
        "run", "running", "ran",
        "sail", "sailed", "sailing",
        "ship", "shipped", "shipping",
        "train", "travel", "traveled", "travelled", "traveling", "travelling",
        "trip", "visit", "visited", "visiting",
        "walk", "walked", "walking",
    }
)
_LOC_MOTION_IRREG_BASE: dict[str, str] = {
    "flew": "fly", "flown": "fly",
    "went": "go", "gone": "go",
    "drove": "drive", "driven": "drive",
    "rode": "ride", "ridden": "ride",
    "ran": "run", "came": "come",
}
_LOC_SKIP_ANCHORS = frozenset(
    {
        "role", "position", "job", "title", "promotion",
        "case", "order", "addition", "charge", "front", "back",
        "return", "fact", "part", "way", "terms", "touch", "contact",
        "memory", "mind",
    }
)
_GENERIC_PERSON_ANCHORS = frozenset(
    {
        "friend", "friends", "person", "people", "someone", "anyone", "everyone",
        "nobody", "somebody", "anybody", "everybody",
        "colleague", "colleagues", "coworker", "coworkers", "neighbor", "neighbors",
        "roommate", "roommates", "flatmate", "flatmates", "housemate", "housemates",
        "classmate", "classmates", "teammate", "teammates", "schoolmate", "schoolmates",
        "workmate", "workmates", "bandmate", "bandmates", "peer", "peers",
        "acquaintance", "acquaintances", "companion", "companions", "buddy", "buddies",
        "brother", "brothers", "sister", "sisters", "mother", "father", "mom", "dad",
        "parent", "parents", "sibling", "siblings", "cousin", "cousins",
        "aunt", "aunts", "uncle", "uncles", "nephew", "nephews", "niece", "nieces",
        "grandparent", "grandparents", "grandfather", "grandmother", "grandpa", "grandma",
        "partner", "partners", "spouse", "spouses", "wife", "wives", "husband", "husbands",
        "boyfriend", "girlfriend", "fiance", "fiancee", "relative", "relatives",
        "son", "sons", "daughter", "daughters", "child", "children", "kid", "kids",
        "boss", "bosses", "manager", "managers", "supervisor", "supervisors",
        "advisor", "advisors", "adviser", "advisers", "mentor", "mentors",
        "client", "clients", "student", "students", "teacher", "teachers",
        "professor", "professors", "tutor", "tutors", "instructor", "instructors",
        "doctor", "doctors", "dentist", "dentists", "therapist", "therapists",
        "counselor", "counselors", "nurse", "nurses", "vet", "veterinarian",
        "lawyer", "lawyers", "attorney", "attorneys", "accountant", "accountants",
        "landlord", "landlords", "tenant", "tenants", "realtor", "realtors",
        "coach", "coaches", "trainer", "trainers", "chef", "chefs", "driver", "drivers",
        "mechanic", "mechanics", "contractor", "contractors", "plumber", "plumbers",
        "electrician", "electricians", "intern", "interns", "assistant", "assistants",
        "guy", "guys", "woman", "women", "man", "men", "girl", "girls", "boy", "boys",
        "runner", "runners", "sprinter", "sprinters", "stranger", "strangers",
        "swimmer", "swimmers", "cyclist", "cyclists", "jogger", "joggers",
        "hiker", "hikers", "athlete", "athletes", "competitor", "competitors",
        "racer", "racers", "player", "players", "walker", "walkers",
        "climber", "climbers", "skier", "skiers", "rider", "riders",
        "visitor", "visitors", "guest", "guests", "participant", "participants",
        "contestant", "contestants", "opponent", "opponents", "rival", "rivals",
        "worker", "workers", "engineer", "engineers", "volunteer", "volunteers",
        "performer", "performers", "artist", "artists", "writer", "writers",
        "singer", "singers",
        "captain", "captains", "newcomer", "newcomers", "passerby", "passersby",
    }
)
# Each group starts with its canonical term. The same aliases expand a
# personal lookup and decide whether an answer is about the requested subject.
_ENTITY_TERMS = {
    "animal_species": (
        "dog puppy pup hound mutt retriever terrier poodle beagle bulldog collie corgi dachshund husky "
        "labrador spaniel pug shepherd chihuahua dalmatian boxer greyhound",
        "cat kitten kitty tabby feline siamese persian calico shorthair", "ferret",
        "bird parrot parakeet cockatiel canary finch budgie macaw owl pigeon dove cockatoo lovebird chick",
        "rabbit bunny hare", "hamster", "guinea", "gerbil", "mouse", "rat",
        "fish goldfish betta guppy koi tetra", "turtle tortoise", "lizard gecko iguana chameleon",
        "snake boa", "horse pony mare stallion foal colt filly mustang", "hedgehog", "chinchilla",
        "frog toad", "duck duckling", "chicken hen rooster", "goat", "pig piglet",
    ),
    "vehicle_type": (
        "bicycle bike ebike tricycle", "car sedan suv coupe hatchback minivan truck pickup van",
        "motorcycle motorbike moped", "boat kayak canoe sailboat yacht", "scooter",
    ),
    "kinship": (
        "brother", "sister", "father dad", "mother mom", "husband", "wife", "son", "daughter", "uncle", "aunt",
        "grandfather grandpa", "grandmother grandma", "cousin", "nephew", "niece",
    ),
}
_ANIMAL_TERMS = {group.partition(" ")[0]: group for group in _ENTITY_TERMS["animal_species"]}
_DISJOINT_ENTITY_KINDS = {
    word: (kind, group[0])
    for kind, groups in _ENTITY_TERMS.items()
    for group in map(str.split, groups)
    for word in group
}
_PRONOUN_CONT_RE = re.compile(
    r"^\s*(?:(?:then|later|eventually|soon|afterward|afterwards|meanwhile|next|finally|and|but),?\s+)?"
    r"(?:he|she|they|his|her|their)\b",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"\b(?:not|never|didn't|did\s+not|wasn't|was\s+not|weren't|were\s+not|hasn't|has\s+not|haven't|have\s+not|couldn't|could\s+not)\b",
    re.IGNORECASE,
)
_ENTITY_KIND_RE = re.compile(
    r"\b(?i:my|our|the|a|an|his|her|their|your)\s+"
    r"(?:(?P<mod>[a-z]{2,15})\s+)?"
    r"(?P<kind>[a-z]{3,20})\s+"
    r"(?P<name>[A-Z][A-Za-z0-9'-]+)(?:['’]s)?\b"
)
_EVIDENCE_NAMED_KIND_RE = re.compile(
    r"\b(?i:my|our|the|a|an|his|her|their|your)\s+"
    r"(?:(?P<mod>[a-z]{2,15})\s+)?"
    r"(?P<kind>[a-z]{3,20})\s+"
    r"(?:(?:named|called)\s+)?"
    r"(?P<name>[A-Z][A-Za-z0-9'-]+)\b"
)
_EVIDENCE_COPULA_KIND_RE = re.compile(
    r"\b(?P<name>[A-Z][A-Za-z0-9'-]+)\s+(?i:is|was)\s+"
    r"(?i:a|an|my|our|the)\s+(?:(?P<mod>[a-z]{2,15})\s+)?(?P<kind>[a-z]{3,20})\b"
)
_UNQUOTED_SPAN_RE = re.compile(
    r"\b(?P<span>[A-Z][A-Za-z0-9'-]+(?:(?:\s+(?:of|the|and|in|on|for|to|at|by|a|an|de|la|el)){1,2}\s+[A-Z][A-Za-z0-9'-]+|\s+[A-Z][A-Za-z0-9'-]+)+)\b"
)
_TEMPORAL_MOD_OR_PREP_ALT = "|".join(sorted(_TEMPORAL_MODIFIER_PREFIXES | _TEMPORAL_PREP_SKIP))
_TEMPORAL_INTERVENING_ALT = "|".join(sorted(_TEMPORAL_INTERVENING_MODS))
_WEEKDAY_UNIT_ALT = "|".join(sorted(_WEEKDAYS_AND_UNITS_LOWER | _TEMPORAL_WORDS_LOWER))
_DAY_PART_ALT = "|".join(sorted(_DAY_PARTS_LOWER))
_TEMPORAL_COMMA_PREFIX_BEFORE_RE = re.compile(
    rf"\b(?:{_TEMPORAL_MOD_OR_PREP_ALT})"
    rf"(?:\s+(?:(?:{_TEMPORAL_INTERVENING_ALT})|\d+)(?:\s+of)?)?"
    rf"\s+(?:{_WEEKDAY_UNIT_ALT})(?:\s+(?:{_DAY_PART_ALT}))?"
    rf"(?:,\s*(?:{_WEEKDAY_UNIT_ALT})(?:\s+(?:{_DAY_PART_ALT}))?)*"
    rf",\s*(?:(?:and|or)\s+)?$",
    re.IGNORECASE,
)


def _clean_str(val: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", val).split()).strip()


def _utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


_IRREGULAR_VERB_BASE = _past_forms(
    "ran won bought took taken wrote written rode ridden drove driven flew flown swam swum ate "
    "eaten drank drunk sang sung spoke spoken broke broken chose chosen gave given built spent sent "
    "kept slept met made paid sold told taught caught brought thought fought sought heard held lost "
    "began begun forgot forgotten wore worn fell fallen left",
    told="tell", thought="think", left="leave",
)


def _simple_stem(word: str) -> str:
    w = word.lower().strip()
    if w in _IRREGULAR_VERB_BASE:
        return _IRREGULAR_VERB_BASE[w]
    if len(w) <= 3:
        return w
    for suffix in ("ied", "ies"):
        if w.endswith(suffix) and len(w) > len(suffix) + 2:
            return w[: -len(suffix)] + "y"
    for suffix in ("ing", "ed", "es", "s"):
        if w.endswith(suffix) and len(w) > len(suffix) + 2:
            base = w[: -len(suffix)]
            if len(base) >= 4 and base[-1] == base[-2]:
                base = base[:-1]
            return base
    return w


_GENERIC_PERSON_STEMS = frozenset({_simple_stem(w) for w in _GENERIC_PERSON_ANCHORS})


_TEMPORAL_SEASON_BEFORE_RE = re.compile(
    r"(?:in|during|back\s+in|throughout|until|since|before|after|this|last|next|every|each|early|mid|late|the)\s+$",
    re.IGNORECASE,
)
_TEMPORAL_SEASON_AFTER_RE = re.compile(
    r"^\s+(?:(?:19|20)\d{2}|semester|season|term|quarter)\b",
    re.IGNORECASE,
)


def _content_tokens(text: str) -> set[str]:
    out: set[str] = set()
    low_text = text.lower()
    for m in re.finditer(r"[a-z]{3,}", low_text):
        tok = m.group(0)
        if tok in _COMMON_NON_ANCHOR_WORDS or tok in _SENTENCE_LEAD_CAP_SKIP:
            continue
        if tok in _TEMPORAL_WORDS_LOWER:
            if (
                tok == "fall"
                and not _TEMPORAL_SEASON_BEFORE_RE.search(low_text[: m.start()])
                and not _TEMPORAL_SEASON_AFTER_RE.match(low_text[m.end() :])
            ):
                out.add("fall")
            continue
        out.add(_simple_stem(tok))
    return out


_CHOICE = re.compile(r"\b(?:" + "|".join(sorted(_COMPARATIVE_CHOICE_CUES)) + r")\b", re.I)
_CHOICE_FILLER = {"and", *map(_simple_stem, _COMPARATIVE_CHOICE_CUES)}
_PET_NAME = re.compile(
    r"\b(?:name (?:of )?my (?:pet )?(\w+)|my (?:pet )?(\w+)['’]s name)\s*[?.!]*$", re.I,
)


def _self_facts(facts, at, *, historical=False):
    for f in facts:
        if f.speaker_role.lower() != "user" or f.subject.lower() not in {"user", "self", "i"}:
            continue
        if historical or (at is None and f.is_current):
            yield f
        elif at is not None:
            start, end = _utc(f.valid_from), _utc(f.valid_to)
            if (start is None or start <= at) and (end is None or at < end):
                yield f


def _pet_name_mismatch(query, facts, texts, at):
    if not facts or not (name := _PET_NAME.search(query)):
        return None
    animal = (name[1] or name[2]).lower()
    kind = _DISJOINT_ENTITY_KINDS.get(animal)
    if not kind or kind[0] != "animal_species":
        return None
    # A name from another species cannot ground the request. Do not infer
    # the user has no such pet, especially if another record supports it.
    different = False
    for f in _self_facts(facts, at):
        if f.predicate not in {"family_pet", "has_pet"}:
            continue
        species = f.scope.get("species") or str(f.value).partition(" ")[0]
        known = _DISJOINT_ENTITY_KINDS.get(str(species).lower())
        if known == kind:
            return None
        if known and known[0] == "animal_species":
            different = True
    if not different or any(_DISJOINT_ENTITY_KINDS.get(w) == kind
                            for text in texts for w in re.findall(r"\w+", text.lower())):
        return None
    return PremiseMismatch(
        "missing_entity", animal, None, 0.88,
        f"The available records do not establish the name of your {animal}.",
    )


def _user_role_entries(
    rows: Sequence[Mapping[str, Any] | Any],
) -> list[tuple[str, datetime | None]]:
    """Keep speaker, subject attribution, and timestamp when reading legacy text evidence."""
    entries: list[tuple[str, datetime | None]] = []
    for row in rows:
        get = row.get if isinstance(row, Mapping) else lambda key, default=None: getattr(row, key, default)
        subject = str(get("subject") or "user").lower()
        if subject not in {"user", "self", "i"}:
            continue
        content, offset = str(get("content") or ""), get("content_start", 0)
        if ranges := _user_ranges(content, get, offset):
            stamp = _utc(get("created_at"))
            for start, end in ranges:
                entries.append((content[start - offset:end - offset], stamp))
    return entries


_CALENDAR_TERMS = _WEEKDAYS_AND_UNITS_LOWER | _TEMPORAL_WORDS_LOWER
_WEEKDAY_NAMES = _FULL_WEEKDAYS_OR_DEICTIC_LOWER | _ABBR_WEEKDAYS_LOWER
_NUMBERED_PERIOD = re.compile(
    rf"\b(?:{'|'.join(sorted(_TEMPORAL_MODIFIER_PREFIXES))})\s+\d+(?:\s+of)?\s+$", re.IGNORECASE,
)


def _daypart_title(words: list[str], day: int) -> bool:
    """Keep 'Friday Night' at the end of a span and titles like 'Friday Night News'."""
    return (
        day + 1 < len(words) and words[day + 1] in _DAY_PARTS_LOWER
        and (day + 2 == len(words) or words[day + 2] in _WEEKDAY_NIGHT_TITLE_FOLLOWS)
    )


def _after_period(words: list[str], day: int, *, bare: bool = False) -> int:
    """Skip a time expression including coordinated periods, stopping before a title."""
    end = len(words)
    while True:
        i = day + 1
        if i < end and words[i] in _DAY_PARTS_LOWER:
            i += 1
        day = i + 1
        if day >= end or words[i] not in {"and", "or"}:
            return i
        if bare:
            if words[day] not in _WEEKDAY_NAMES or _daypart_title(words, day):
                return i
        elif words[day] not in _CALENDAR_TERMS or (
            day + 2 < end and words[day] in _FULL_WEEKDAYS_OR_DEICTIC_LOWER and _daypart_title(words, day)
        ):
            return i


def _entity_name_tokens(
    tokens: list[str], prefix: str, all_evidence_texts: list[str], combined_norm: str,
) -> list[str]:
    """Trim leading dates and sentence framing without discarding words inside names."""
    words = [token.lower() for token in tokens]
    end = len(words)
    sentence_start = not prefix or bool(re.search(r"[.!?;\n]\s*$", prefix))
    i = 0
    while i < end:
        head = words[i]
        first = i == 0 and sentence_start
        if (
            i == 0 and prefix and head in _CALENDAR_TERMS
            and not (head in _FULL_WEEKDAYS_OR_DEICTIC_LOWER and _daypart_title(words, i))
            and (_NUMBERED_PERIOD.search(prefix) or _TEMPORAL_COMMA_PREFIX_BEFORE_RE.search(prefix))
        ):
            i = _after_period(words, i)
            continue
        if head in _SENTENCE_LEAD_CAP_SKIP or (first and head in _UNQUOTED_LEAD_VERB_SKIP):
            i += 1
            if (
                head in _TEMPORAL_PREP_SKIP and i < end and words[i] in _WEEKDAYS_AND_UNITS_LOWER
                and not _daypart_title(words, i)
            ):
                i += 1
                if i < end and words[i] in _DAY_PARTS_LOWER:
                    i += 1
            continue
        if i + 1 == end:
            break
        following = words[i + 1]
        if head in _TEMPORAL_MODIFIER_PREFIXES:
            # 'every Monday', 'every other Monday', 'every couple of Mondays'
            day = i + 1
            if following in _TEMPORAL_INTERVENING_MODS or following.isdigit():
                day += 1
                if day < end and words[day] == "of":
                    day += 1
            if day < end and words[day] in _CALENDAR_TERMS:
                if words[day] not in _FULL_WEEKDAYS_OR_DEICTIC_LOWER or not _daypart_title(words, day):
                    i = _after_period(words, day)
                    continue
                if day == i + 3 and day + 2 < end:
                    i = day  # 'Every Couple of Friday Night News' names a show.
                    continue
        if (
            head in _WEEKDAY_NAMES
            and (following in _DAY_PARTS_LOWER or (
                first and head in _FULL_WEEKDAYS_OR_DEICTIC_LOWER and following not in _TITLE_CONNECTORS
            ))
            and not _daypart_title(words, i) and " ".join(words[i:]) not in combined_norm
        ):
            i = _after_period(words, i, bare=True)
            continue
        # Sentence-initial capitalization alone is not evidence of a name.
        if first and not any(re.search(rf"\b{re.escape(tokens[i])}\b", text) for text in all_evidence_texts):
            i += 1
            continue
        break
    while i < end and words[i] in {"and", "or"}:
        i += 1
    while end > i and words[end - 1] in _TITLE_CONNECTORS:
        end -= 1
    return tokens[i:end]


class PremiseConsistencyVerifier:
    """Verifies query presuppositions against episodic memory and trajectories."""

    def verify(
        self,
        query: str,
        facts: Sequence[Assertion | DistilledFact] | EpisodicUserDigest | None = None,
        evidence_rows: Sequence[Mapping[str, Any] | Any] | None = None,
        trajectories: Sequence[EntityAttributeTrajectory] | None = None,
        *,
        evaluated_at: datetime | None = None,
    ) -> PremiseVerificationResult:
        """Deconstruct and verify query premises, returning structured mismatches and clean abstention."""
        if _is_instruction(query):
            return PremiseVerificationResult(
                is_consistent=True,
                abstention_recommended=False,
                mismatches=(),
                clean_abstention_text=None,
            )
        at = _utc(evaluated_at)
        if at is not None:
            eligible_rows = []
            for row in evidence_rows or []:
                stamp = row.get("created_at") if isinstance(row, Mapping) else getattr(row, "created_at", None)
                created_at = _utc(stamp)
                if stamp is not None and (created_at is None or created_at > at):
                    continue
                eligible_rows.append(row)
            evidence_rows = eligible_rows

        records, history, texts = self._normalize_inputs(facts, evidence_rows, trajectories)
        entries = _user_role_entries(evidence_rows or ())
        user_texts = [text for text, _ in entries]
        # Keep the established order. The first mismatch determines the public reply.
        checks = (
            self._check_role_title(query, records, history, user_texts, at),
            self._check_quoted_entity(query, texts),
            self._check_location_conflict(query, user_texts),
            _pet_name_mismatch(query, records, user_texts, at) or self._check_entity_conflict(query, user_texts),
            self._check_unquoted_entity(query, user_texts, texts),
            self._check_temporal_event_conflict(query, entries, at),
            self._check_counterfactual_comparison(query, user_texts),
        )
        mismatches = tuple(m for m in checks if m is not None)
        return PremiseVerificationResult(
            is_consistent=not mismatches,
            abstention_recommended=bool(mismatches),
            mismatches=mismatches,
            clean_abstention_text=mismatches[0].candidate_unanswerability_signal if mismatches else None,
        )

    def _normalize_inputs(
        self,
        facts: Sequence[Assertion | DistilledFact] | EpisodicUserDigest | None,
        evidence_rows: Sequence[Mapping[str, Any] | Any] | None,
        trajectories: Sequence[EntityAttributeTrajectory] | None,
    ) -> tuple[list[DistilledFact], list[EntityAttributeTrajectory], list[str]]:
        distilled_facts: list[DistilledFact] = []
        raw_trajectories: list[EntityAttributeTrajectory] = list(trajectories or [])
        all_evidence_texts: list[str] = []

        if isinstance(facts, EpisodicUserDigest):
            distilled_facts.extend(facts.facts)
            if not raw_trajectories and facts.trajectories:
                raw_trajectories.extend(facts.trajectories)
        elif facts is not None:
            for f in facts:
                if isinstance(f, DistilledFact):
                    distilled_facts.append(f)
                elif isinstance(f, Assertion):
                    # Convert Assertion to DistilledFact representation
                    qualifiers = getattr(f, "qualifiers", {}) or {}
                    speaker_role = (
                        str(qualifiers.get("speaker_role") or "user").strip().lower()
                    )
                    fact_id = getattr(f, "assertion_id", getattr(f, "id", ""))
                    val = getattr(f, "object_value", getattr(f, "object", None))
                    distilled_facts.append(
                        DistilledFact(
                            fact_id=str(fact_id),
                            speaker_role=speaker_role,
                            category=f.predicate,
                            subject=f.subject,
                            predicate=f.predicate,
                            value=val,
                            valid_from=f.valid_from,
                            valid_to=f.valid_to,
                            is_current=f.valid_to is None,
                            scope=f.scope,
                        )
                    )

        if evidence_rows:
            for row in evidence_rows:
                if isinstance(row, Mapping):
                    content = str(row.get("content") or "").strip()
                else:
                    content = str(getattr(row, "content", "") or "").strip()
                if content:
                    all_evidence_texts.append(content)

        return distilled_facts, raw_trajectories, all_evidence_texts

    def _check_role_title(
        self,
        query: str,
        facts: list[DistilledFact],
        trajectories: list[EntityAttributeTrajectory],
        evidence_texts: list[str],
        evaluated_at: datetime | None,
    ) -> PremiseMismatch | None:
        """Check if query presupposes a role/title that contradicts episodic records."""
        m = _ROLE_TITLE_RE.search(query)
        if not m:
            return None
        # "promoted to X" / "hired as X" presuppose a recorded event, which the
        # user's own event reports can refute even in past tense.
        event_premise = re.match(r"promot|hired", m.group(0), re.IGNORECASE) is not None
        past_tense = re.search(
            r"\b(?:did\s+I|was\s+I|when\s+I\s+was|former|previous|used\s+to)\b"
            r"|\b(?:what|which|who|where|when|why|how)\b[^.!?;]*?\b(?:did|was|were|had)\b",
            query,
            re.IGNORECASE,
        ) is not None
        if past_tense and not event_premise:
            # Past-tense questions need not put I after the auxiliary ("what
            # were my duties", "which tasks were assigned to me", etc.). A
            # query-time title cannot refute an unspecified historical role.
            return None

        # Keep the leading capitalised title ("Release Manager involve" -> "Release Manager").
        lead = re.match(
            r"[A-Z][A-Za-z0-9/&-]*(?:\s+(?:(?:of|and|for|&)\s+)?[A-Z][A-Za-z0-9/&-]*)*",
            _clean_str(m.group("title")),
        )
        if lead is None:
            return None
        presupposed_title = lead.group(0)
        presupposed_norm = presupposed_title.lower()
        # The user said this title in their own words; never claim they did not.
        if any(re.search(r"\b" + re.escape(presupposed_norm) + r"\b", text, re.IGNORECASE) for text in evidence_texts):
            return None

        # Collect eligible user titles, not the first role returned by retrieval.
        titles: set[str] = set()
        for traj in trajectories:
            if traj.entity.lower() in {"user", "self", "i"} and traj.attribute.lower() in {"title", "role", "position", "career"}:
                if past_tense:  # a past event may match any recorded title, not only the current one
                    titles.update(_clean_str(str(s.value)) for s in traj.steps if s.value)
                    continue
                curr = traj.as_of(evaluated_at) if evaluated_at else traj.current
                if curr and curr.value:
                    titles.add(_clean_str(str(curr.value)))

        for f in _self_facts(facts, evaluated_at, historical=past_tense):
            if f.value and f.predicate.lower() in {"career_title", "job_title", "role", "position", "promoted_to"}:
                titles.add(_clean_str(str(f.value)))

        # Raw self-reports can corroborate structured facts or expose ambiguity.
        if evidence_texts:
            title_pattern = re.compile(
                r"\b(?:[Pp]romoted\s+to|[Mm]y\s+(?:new\s+)?(?:title|role|position)\s+is|[Ss]tarted\s+(?:a\s+|my\s+)?(?:new\s+)?(?:role|position|job)\s+as|[Rr]ole\s+as|[Tt]itle\s+as|[Pp]osition\s+as|[Ww]orking\s+as|[Hh]ired\s+as|[Ss]erving\s+as)"
                r"\s+(?:a\s+|an\s+|the\s+)?"
                r"([A-Z][a-zA-Z0-9/&-]+(?:\s+(?:of|and|for|[A-Z][a-zA-Z0-9/&-]+)){0,5})"
                r"(?:[.,;!\n?]|\s+(?:at|in|for|since|recently|last|this|and|but|where|when)\b|$)"
            )
            for text in evidence_texts:
                for sentence in re.split(r"[.!?;\n]+", text):
                    for tm in title_pattern.finditer(sentence):
                        prefix = sentence[:tm.start()].strip()
                        # Only an affirmative self-report can refute a user premise.
                        # Third-party, hypothetical, negated, and former roles are
                        # not a current exclusive user title.
                        if not re.fullmatch(
                            r"(?:I(?:['’]ve|['’]m|\s+(?:am|was|have|been|got|get|just|recently|currently|now|also|finally))*|my)?",
                            prefix, re.IGNORECASE,
                        ):
                            continue
                        if re.search(r"\b(?:not|never|no longer|used to|formerly|if|would|might)\b", sentence, re.IGNORECASE):
                            continue
                        titles.add(_clean_str(tm.group(1)))
        # Multiple roles can describe a promotion, history, or concurrent jobs.
        # Retrieval order alone cannot establish a contradiction.
        if any(presupposed_norm == title.lower() for title in titles):
            return None
        actual_title = next(iter(titles)) if len(titles) == 1 else None

        if actual_title:
            actual_norm = actual_title.lower()
            # If the presupposed title contradicts the recorded title (e.g. Manager vs Senior Tech Lead)
            if presupposed_norm != actual_norm and not (
                presupposed_norm in actual_norm or actual_norm in presupposed_norm
            ):
                # Ensure it's genuinely different (e.g. "Software Engineer Manager" vs "Senior Tech Lead")
                return PremiseMismatch(
                    mismatch_type="role_title_conflict",
                    query_premise=f"role as {presupposed_title}",
                    factual_grounding=f"role as {actual_title}",
                    confidence=0.95,
                    candidate_unanswerability_signal=(
                        f"The chat history does not indicate you hold a {presupposed_title} role; "
                        f"your records refer to your role as {actual_title}."
                    ),
                )

        return None

    def _check_quoted_entity(
        self,
        query: str,
        evidence_texts: list[str],
    ) -> PremiseMismatch | None:
        """Check whether an explicitly double-quoted proper title/name in the query is absent from evidence."""
        if not evidence_texts:
            return None
        combined_lower = "\n".join(evidence_texts).lower()
        for m in _QUOTED_PREMISE_RE.finditer(query):
            quoted = _clean_str(m.group("quoted"))
            words = [w for w in re.findall(r"[A-Za-z0-9]+", quoted.lower()) if len(w) >= 3]
            if len(words) < 2:
                continue
            if quoted.lower() in combined_lower:
                continue
            if sum(1 for w in words if w in combined_lower) == 0:
                return PremiseMismatch(
                    mismatch_type="missing_entity",
                    query_premise=f'"{quoted}"',
                    factual_grounding=None,
                    confidence=0.88,
                    candidate_unanswerability_signal=(
                        f'The chat history does not mention "{quoted}".'
                    ),
                )
        return None

    def _check_location_conflict(
        self,
        query: str,
        user_texts: list[str],
    ) -> PremiseMismatch | None:
        if not user_texts:
            return None
        combined = "\n".join(user_texts)
        q_stems = _content_tokens(query)
        sentences = [s.strip() for text in user_texts for s in re.split(r"[.!?;\n]+", text) if s.strip()]

        for m in _LOC_PHRASE_RE.finditer(query):
            anchor = m.group("anchor").strip()
            anchor_low = anchor.lower()
            anchor_stem = _simple_stem(anchor)
            anchor_canon = _LOC_MOTION_IRREG_BASE.get(anchor_low, anchor_stem)
            prep = m.group("prep").lower()
            if prep in {"to", "from"} and anchor_low not in _LOC_MOTION_TRAVEL_ANCHORS and anchor_stem not in _LOC_MOTION_TRAVEL_ANCHORS:
                continue
            raw_loc = _clean_str(m.group("loc"))
            if raw_loc.endswith(("'s", "’s")):
                continue
            loc_parts = raw_loc.split()
            while loc_parts and loc_parts[-1].lower() in _TEMPORAL_WORDS_LOWER:
                loc_parts.pop()
            if not loc_parts:
                continue
            q_loc = " ".join(loc_parts)
            q_loc_low = q_loc.lower()
            if q_loc_low in _TEMPORAL_WORDS_LOWER or q_loc_low in _SENTENCE_LEAD_CAP_SKIP:
                continue
            if anchor_low in _LOC_SKIP_ANCHORS or anchor_low in _GENERIC_PERSON_ANCHORS or anchor_stem in _GENERIC_PERSON_STEMS:
                continue
            if re.search(rf"\b{re.escape(q_loc)}\b", combined, re.IGNORECASE):
                continue

            loc_q_stems = q_stems - _content_tokens(q_loc)
            non_person_q_stems = loc_q_stems - _GENERIC_PERSON_STEMS
            if not non_person_q_stems:
                continue
            non_person_q_canon = {_LOC_MOTION_IRREG_BASE.get(st, st) for st in non_person_q_stems}

            others: dict[str, tuple[str, str]] = {}
            for sent in sentences:
                sent_stems = _content_tokens(sent)
                sent_canon = {_LOC_MOTION_IRREG_BASE.get(st, st) for st in sent_stems}
                if not (non_person_q_canon & sent_canon):
                    continue
                for em in _LOC_PHRASE_RE.finditer(sent):
                    ev_anchor = em.group("anchor").strip()
                    ev_anchor_low = ev_anchor.lower()
                    ev_anchor_stem = _simple_stem(ev_anchor)
                    ev_anchor_canon = _LOC_MOTION_IRREG_BASE.get(ev_anchor_low, ev_anchor_stem)
                    ev_prep = em.group("prep").lower()
                    if (
                        ev_prep in {"to", "from"}
                        and ev_anchor_low not in _LOC_MOTION_TRAVEL_ANCHORS
                        and ev_anchor_stem not in _LOC_MOTION_TRAVEL_ANCHORS
                    ):
                        continue
                    if ev_anchor_low in _LOC_SKIP_ANCHORS or ev_anchor_low in _GENERIC_PERSON_ANCHORS or ev_anchor_stem in _GENERIC_PERSON_STEMS:
                        continue
                    ev_raw_loc = _clean_str(em.group("loc"))
                    if ev_raw_loc.endswith(("'s", "’s")):
                        continue
                    ev_parts = ev_raw_loc.split()
                    while ev_parts and ev_parts[-1].lower() in _TEMPORAL_WORDS_LOWER:
                        ev_parts.pop()
                    if not ev_parts:
                        continue
                    actual_loc = " ".join(ev_parts)
                    actual_low = actual_loc.lower()
                    if actual_low in _TEMPORAL_WORDS_LOWER or actual_low in _SENTENCE_LEAD_CAP_SKIP:
                        continue
                    anchor_aligned = (
                        anchor_canon == ev_anchor_canon
                        or ev_anchor_canon in non_person_q_canon
                        or (anchor_canon in sent_canon and len(non_person_q_canon & sent_canon) >= 2)
                    )
                    if not anchor_aligned:
                        continue
                    if actual_low != q_loc_low:
                        others.setdefault(actual_low, (ev_prep, actual_loc))
            # Two or more other places mean several trips or events, not a contradiction.
            if len(others) == 1:
                ev_prep, actual_loc = next(iter(others.values()))
                return PremiseMismatch(
                    mismatch_type="location_conflict",
                    query_premise=f"{prep} {q_loc}",
                    factual_grounding=f"{ev_prep} {actual_loc}",
                    confidence=0.90,
                    candidate_unanswerability_signal=(
                        f"No record mentions {q_loc}; the related record mentions {actual_loc}."
                    ),
                )
        return None

    def _check_entity_conflict(
        self,
        query: str,
        user_texts: list[str],
    ) -> PremiseMismatch | None:
        if not user_texts:
            return None
        combined = "\n".join(user_texts)
        sentences = [s.strip() for text in user_texts for s in re.split(r"[.!?;\n]+", text) if s.strip()]

        for m in _ENTITY_KIND_RE.finditer(query):
            q_mod = (m.group("mod") or "").lower()
            q_kind = m.group("kind").lower()
            name = _clean_str(m.group("name"))
            if q_mod and q_mod not in _ENTITY_OPT_MODIFIERS:
                continue
            if (
                q_kind in _COMMON_NON_ANCHOR_WORDS
                or q_kind in _TEMPORAL_WORDS_LOWER
                or name.lower() in _TEMPORAL_WORDS_LOWER
                or name.lower() in _SENTENCE_LEAD_CAP_SKIP
            ):
                continue
            if not re.search(rf"\b{re.escape(name)}\b", combined):
                continue
            matching_sents = [s for s in sentences if re.search(rf"\b{re.escape(name)}\b", s)]
            if any(re.search(rf"\b{re.escape(q_kind)}s?\b", s, re.IGNORECASE) for s in matching_sents):
                continue
            for sent in matching_sents:
                for pat in (_EVIDENCE_NAMED_KIND_RE, _EVIDENCE_COPULA_KIND_RE):
                    for em in pat.finditer(sent):
                        if em.group("name") != name:
                            continue
                        ev_mod = (em.group("mod") or "").lower()
                        if ev_mod and ev_mod not in _ENTITY_OPT_MODIFIERS:
                            continue
                        ev_kind = em.group("kind").lower()
                        if (
                            ev_kind in _COMMON_NON_ANCHOR_WORDS
                            or ev_kind in _TEMPORAL_WORDS_LOWER
                            or ev_kind in _ENTITY_OPT_MODIFIERS
                        ):
                            continue
                        q_cat = _DISJOINT_ENTITY_KINDS.get(q_kind)
                        ev_cat = _DISJOINT_ENTITY_KINDS.get(ev_kind)
                        if q_cat is None or ev_cat is None:
                            continue
                        disjoint = (
                            (q_cat[0] == ev_cat[0] and q_cat[1] != ev_cat[1])
                            or {q_cat[0], ev_cat[0]} == {"animal_species", "kinship"}
                        )
                        if disjoint:
                            return PremiseMismatch(
                                mismatch_type="entity_conflict",
                                query_premise=f"{q_kind} {name}",
                                factual_grounding=f"{ev_kind} {name}",
                                confidence=0.92,
                                candidate_unanswerability_signal=(
                                    f"The chat history describes {name} as a {ev_kind}, not a {q_kind}."
                                ),
                            )
        return None

    def _check_unquoted_entity(
        self,
        query: str,
        user_texts: list[str],
        all_evidence_texts: list[str],
    ) -> PremiseMismatch | None:
        if not user_texts or not all_evidence_texts:
            return None
        role_spans = [m.span("title") for m in _ROLE_TITLE_RE.finditer(query)]
        combined_norm = " ".join("\n".join(all_evidence_texts).lower().split())

        candidates: list[list[str]] = []
        for m in _UNQUOTED_SPAN_RE.finditer(query):
            s_start, s_end = m.span("span")
            if any(not (s_end <= rs or s_start >= re_idx) for rs, re_idx in role_spans):
                continue
            tokens = _entity_name_tokens(m.group("span").split(), query[:s_start], all_evidence_texts, combined_norm)
            # "Redis for the Orders API" names two entities; "Night at the Museum" is one title.
            parts: list[list[str]] = [[]]
            for tok in tokens:
                if tok.lower() in _ENTITY_PREPOSITIONS:
                    parts.append([])
                else:
                    parts[-1].append(tok)
            parts = [part[next((i for i, t in enumerate(part) if t.lower() not in {"the", "a", "an"}), len(part)):] for part in parts]
            if len(parts) > 1 and all(
                sum(t[0].isupper() for t in part) >= 2
                or (len(part) == 1 and any(re.search(rf"\b{re.escape(part[0])}\b", text) for text in all_evidence_texts))
                for part in parts
            ):
                candidates.extend(parts)
            else:
                candidates.append(tokens)

        for tokens in candidates:
            if len(tokens) < 2:
                continue
            cap_words = [
                t
                for t in tokens
                if t[0].isupper()
                and t.lower() not in _TITLE_CONNECTORS
                and t.lower() not in _TEMPORAL_WORDS_LOWER
                and t.lower() not in _SENTENCE_LEAD_CAP_SKIP
            ]
            if len(cap_words) < 2:
                continue

            # Coordinated proper entities ("Sarah and David", "Bank of America and Chase",
            # "Alice and the Queen of Hearts") must not be treated as a single contiguous
            # title when each coordinated segment has capitalized content grounded separately.
            if any(t.lower() in _SEGMENT_SPLIT for t in tokens):
                segments: list[list[str]] = [[]]
                for tok in tokens:
                    if tok.lower() in _SEGMENT_SPLIT:
                        if segments[-1]:
                            segments.append([])
                    else:
                        segments[-1].append(tok)
                segments = [seg for seg in segments if seg]
                if len(segments) >= 2:
                    all_segments_grounded = True
                    for raw_seg in segments:
                        seg = list(raw_seg)
                        while seg and seg[0].lower() in _TITLE_CONNECTORS:
                            seg.pop(0)
                        while seg and seg[-1].lower() in _TITLE_CONNECTORS:
                            seg.pop()
                        if not seg:
                            all_segments_grounded = False
                            break
                        seg_caps = [
                            w
                            for w in seg
                            if w[0].isupper()
                            and w.lower() not in _TITLE_CONNECTORS
                            and w.lower() not in _TEMPORAL_WORDS_LOWER
                            and w.lower() not in _SENTENCE_LEAD_CAP_SKIP
                        ]
                        if not seg_caps:
                            all_segments_grounded = False
                            break
                        if len(seg) == 1:
                            if not any(
                                re.search(rf"\b{re.escape(seg[0])}\b", text)
                                for text in all_evidence_texts
                            ):
                                all_segments_grounded = False
                                break
                        else:
                            seg_norm = " ".join(w.lower() for w in seg)
                            seg_cap_pat = (
                                r"\b"
                                + r"(?:\s+\w+){0,3}\s+".join(re.escape(cw) for cw in seg_caps)
                                + r"\b"
                            )
                            if seg_norm not in combined_norm and not any(
                                re.search(seg_cap_pat, text) for text in all_evidence_texts
                            ):
                                all_segments_grounded = False
                                break
                    if all_segments_grounded:
                        continue

            has_connector = any(t.lower() in _TITLE_CONNECTORS for t in tokens)
            has_scattered_hit = any(re.search(rf"\b{re.escape(cw.lower())}\b", combined_norm) for cw in cap_words)
            if not (has_connector or has_scattered_hit):
                continue
            span = " ".join(tokens)
            span_norm = " ".join(span.lower().split())
            if span_norm in combined_norm:
                continue
            # Also check ordered capitalized words within tight proximity (<= 3 tokens)
            ordered_cap_ok = False
            cap_pat = r"\b" + r"(?:\s+\w+){0,3}\s+".join(re.escape(cw) for cw in cap_words) + r"\b"
            if any(re.search(cap_pat, text) for text in all_evidence_texts):
                ordered_cap_ok = True
            if not ordered_cap_ok:
                return PremiseMismatch(
                    mismatch_type="missing_entity",
                    query_premise=span,
                    factual_grounding=None,
                    confidence=0.88,
                    candidate_unanswerability_signal=(
                        f'The chat history does not mention "{span}".'
                    ),
                )
        return None

    def _extract_explicit_dates(
        self, text: str
    ) -> list[tuple[tuple[int, int | None, int | None], str, tuple[int, int]]]:
        found: list[tuple[tuple[int, int | None, int | None], str, tuple[int, int]]] = []
        used_spans: list[tuple[int, int]] = []
        for m in _ISO_DATE_RE.finditer(text):
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                date(y, mo, d)
            except ValueError:
                continue
            found.append(((y, mo, d), m.group(0), m.span()))
            used_spans.append(m.span())
        for pat in (_MONTH_DAY_YEAR_RE, _DAY_MONTH_YEAR_RE):
            for m in pat.finditer(text):
                sp = m.span()
                if any(not (sp[1] <= us or sp[0] >= ue) for us, ue in used_spans):
                    continue
                mo = _MONTH_MAP.get(m.group("mon").lower().rstrip("."))
                d = int(m.group("day"))
                y = int(m.group("year"))
                if mo is None:
                    continue
                try:
                    date(y, mo, d)
                except ValueError:
                    continue
                found.append(((y, mo, d), m.group(0), sp))
                used_spans.append(sp)
        for m in _MONTH_YEAR_RE.finditer(text):
            sp = m.span()
            if any(not (sp[1] <= us or sp[0] >= ue) for us, ue in used_spans):
                continue
            mo = _MONTH_MAP.get(m.group(1).lower())
            y = int(m.group(2))
            if mo is not None:
                found.append(((y, mo, None), m.group(0), sp))
                used_spans.append(sp)
        for m in _STANDALONE_YEAR_RE.finditer(text):
            sp = m.span(1)
            if any(not (sp[1] <= us or sp[0] >= ue) for us, ue in used_spans):
                continue
            y = int(m.group(1))
            found.append(((y, None, None), m.group(1), sp))
            used_spans.append(sp)
        return found

    def _check_temporal_event_conflict(
        self,
        query: str,
        entries: Sequence[tuple[str, datetime | None]],
        evaluated_at: datetime | None,
    ) -> PremiseMismatch | None:
        q_dates = self._extract_explicit_dates(query)
        if not entries or len(q_dates) != 1:
            return None
        (qy, qm, qd), q_date_label, q_span = q_dates[0]
        q_without_date = (query[: q_span[0]] + " " + query[q_span[1] :]).strip()
        q_propers = {
            tok
            for tok in re.findall(r"\b[A-Z][A-Za-z0-9'-]+\b", q_without_date)
            if tok.lower() not in _SENTENCE_LEAD_CAP_SKIP and tok.lower() not in _TEMPORAL_WORDS_LOWER
        }
        q_stems = _content_tokens(q_without_date)
        if not q_propers and len(q_stems) < 2:
            return None

        any_compatible = False
        conflicts: dict[tuple[int, int | None, int | None], str] = {}

        for text, stamp in entries:
            for sent in re.split(r"[.!?;\n]+", text):
                sent = sent.strip()
                if not sent:
                    continue
                if q_propers:
                    if not any(re.search(rf"\b{re.escape(p)}\b", sent, re.IGNORECASE) for p in q_propers):
                        continue
                else:
                    if len(_content_tokens(sent) & q_stems) < 2:
                        continue

                sent_dates: list[tuple[tuple[int, int | None, int | None], str]] = [
                    (dtup, lbl) for dtup, lbl, _sp in self._extract_explicit_dates(sent)
                ]
                if stamp is not None:
                    q_date_ref = evaluated_at.date() if evaluated_at is not None else stamp.date()
                    resolved = resolve_inline_temporal_expressions(
                        sent,
                        session_index=0,
                        turn_index=0,
                        speaker="user",
                        anchor_date=stamp.date(),
                        query_date=q_date_ref,
                    )
                    for anchor in resolved:
                        if anchor.is_ambiguous:
                            continue
                        rd = anchor.resolved_date
                        sent_dates.append(((rd.year, rd.month, rd.day), rd.isoformat()))
                # An undated mention written on the queried date can be that event.
                if not sent_dates and stamp is not None:
                    sd = stamp.date()
                    if qy == sd.year and qm in (None, sd.month) and qd in (None, sd.day):
                        any_compatible = True

                for (ey, em, ed), ev_label in sent_dates:
                    compatible = (
                        qy == ey
                        and (qm is None or em is None or qm == em)
                        and (qd is None or ed is None or qd == ed)
                    )
                    if compatible:
                        any_compatible = True
                    else:
                        conflicts.setdefault((ey, em, ed), ev_label)

        # Several dated mentions mean recurring events, not a contradiction.
        if not any_compatible and len(conflicts) == 1:
            first_conflict = next(iter(conflicts.values()))
            return PremiseMismatch(
                mismatch_type="temporal_event_conflict",
                query_premise=q_date_label,
                factual_grounding=first_conflict,
                confidence=0.90,
                candidate_unanswerability_signal=(
                    f"No record of that event on {q_date_label} was found; the related record is dated {first_conflict}."
                ),
            )
        return None

    def _check_counterfactual_comparison(
        self,
        query: str,
        user_texts: list[str],
    ) -> PremiseMismatch | None:
        if not user_texts or not _CHOICE.search(query):
            return None

        entities: list[str] = []
        m_between = re.search(
            r"\b(?i:between)\s+([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)?)\s+(?i:and)\s+([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)?)\b",
            query,
        )
        m_or = re.search(
            r"\b([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)?)\s+(?i:or)\s+([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)?)\b",
            query,
        )
        match_pair = m_between or m_or
        if not match_pair:
            return None
        for raw_ent in (match_pair.group(1), match_pair.group(2)):
            ent = _clean_str(raw_ent)
            if ent.lower() not in _TEMPORAL_WORDS_LOWER and ent.lower() not in _SENTENCE_LEAD_CAP_SKIP:
                entities.append(ent)
        if len(entities) < 2:
            return None

        pred_stems = _content_tokens(query)
        for ent in entities:
            pred_stems -= _content_tokens(ent)
        pred_stems -= _CHOICE_FILLER
        if pred_stems & {"purchas", "buy"}:
            pred_stems.update(("purchas", "buy"))
        if not pred_stems:
            return None

        ent_sents_map: dict[str, list[str]] = {ent: [] for ent in entities}
        for text in user_texts:
            active_ent: str | None = None
            for raw_s in re.split(r"[.!?;\n]+", text):
                s = raw_s.strip()
                if not s:
                    continue
                mentioned = [ent for ent in entities if re.search(rf"\b{re.escape(ent)}\b", s)]
                if len(mentioned) == 1:
                    ent = mentioned[0]
                    ent_sents_map[ent].append(s)
                    active_ent = ent
                elif len(mentioned) > 1:
                    for ent in mentioned:
                        ent_sents_map[ent].append(s)
                    active_ent = None
                elif active_ent is not None and _PRONOUN_CONT_RE.match(s):
                    ent_sents_map[active_ent].append(s)
                else:
                    active_ent = None

        # The two alternatives may both be mentioned for unrelated reasons.
        # Keep the actual predicate attached to its own subject.
        missing = [
            ent for ent, sentences in ent_sents_map.items()
            if sentences and not any(
                _content_tokens(sent) & pred_stems and not _NEGATION_RE.search(sent) for sent in sentences
            )
        ]
        if len(missing) == len(entities):
            # Require an explicit action before ruling out both alternatives.
            # A role or state may be established by entirely different words.
            verb = re.search(r"\bwho\s+(\w+)\b", query.lower())
            if not verb or not (verb[1].endswith("ed") or verb[1] in _IRREGULAR_VERB_BASE):
                return None
        if missing and all(ent_sents_map.values()):
            names = " and ".join(missing)
            return PremiseMismatch(
                "counterfactual_comparison", f"{names} ({' '.join(sorted(pred_stems))})",
                None, 0.88, f"The chat history does not establish the comparison premise for {names}.",
            )
        return None
