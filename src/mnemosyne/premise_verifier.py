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

from mnemosyne._temporal_anchors import (
    _MONTH_MAP,
    resolve_inline_temporal_expressions,
)
from mnemosyne.episodic_facts import (
    DistilledFact,
    EntityAttributeTrajectory,
    EpisodicUserDigest,
)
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
    return bool(words) and words[0] not in (_SENTENCE_LEAD_CAP_SKIP | _RECALL_LEAD_VERBS | {"am"})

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
_TEMPORAL_INTERVENING_MODS = frozenset(
    {
        "other",
        "single",
        "alternate",
        "alternating",
        "first",
        "second",
        "third",
        "fourth",
        "fifth",
        "sixth",
        "seventh",
        "eighth",
        "ninth",
        "tenth",
        "last",
        "next",
        "past",
        "previous",
        "following",
        "coming",
        "early",
        "mid",
        "late",
        "entire",
        "whole",
        "full",
        "one",
        "two",
        "three",
        "four",
        "five",
        "six",
        "seven",
        "eight",
        "nine",
        "ten",
        "eleven",
        "twelve",
        "thirteen",
        "fourteen",
        "fifteen",
        "sixteen",
        "seventeen",
        "eighteen",
        "nineteen",
        "twenty",
        "thirty",
        "forty",
        "fifty",
        "hundred",
        "few",
        "several",
        "couple",
        "pair",
        "many",
        "multiple",
        "half",
    }
)
_TEMPORAL_PREP_SKIP = frozenset(
    {"on", "in", "at", "by", "until", "before", "after", "since", "during", "for"}
)
_WEEKDAY_NIGHT_TITLE_FOLLOWS = frozenset(
    {
        "lights",
        "live",
        "fever",
        "football",
        "special",
        "show",
        "movie",
        "movies",
        "game",
        "games",
        "club",
        "series",
        "edition",
        "massacre",
        "news",
        "report",
        "reports",
        "broadcast",
        "program",
        "programme",
        "hour",
        "update",
        "briefing",
        "roundup",
        "review",
        "journal",
        "magazine",
        "digest",
        "comedy",
        "cinema",
        "concert",
        "opera",
        "fights",
        "boxing",
        "hockey",
        "baseball",
        "basketball",
        "soccer",
        "countdown",
        "sports",
        "talk",
        "replay",
        "lineup",
    }
)
_DAY_PARTS_LOWER = frozenset({"morning", "afternoon", "evening", "night"})
_FULL_WEEKDAYS_OR_DEICTIC_LOWER = frozenset(
    {
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "today",
        "yesterday",
        "tomorrow",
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
_DISJOINT_ENTITY_KINDS: dict[str, tuple[str, str]] = {
    **{w: ("animal_species", "dog") for w in (
        "dog", "puppy", "pup", "hound", "mutt", "retriever", "terrier", "poodle",
        "beagle", "bulldog", "collie", "corgi", "dachshund", "husky", "labrador",
        "spaniel", "pug", "shepherd", "chihuahua", "dalmatian", "boxer", "greyhound",
    )},
    **{w: ("animal_species", "cat") for w in (
        "cat", "kitten", "kitty", "tabby", "feline", "siamese", "persian", "calico", "shorthair",
    )},
    "ferret": ("animal_species", "ferret"),
    **{w: ("animal_species", "bird") for w in (
        "bird", "parrot", "parakeet", "cockatiel", "canary", "finch", "budgie",
        "macaw", "owl", "pigeon", "dove", "cockatoo", "lovebird", "chick",
    )},
    **{w: ("animal_species", "rabbit") for w in ("rabbit", "bunny", "hare")},
    "hamster": ("animal_species", "hamster"),
    "guinea": ("animal_species", "guinea"),
    "gerbil": ("animal_species", "gerbil"),
    "mouse": ("animal_species", "mouse"),
    "rat": ("animal_species", "rat"),
    **{w: ("animal_species", "fish") for w in ("fish", "goldfish", "betta", "guppy", "koi", "tetra")},
    **{w: ("animal_species", "turtle") for w in ("turtle", "tortoise")},
    **{w: ("animal_species", "lizard") for w in ("lizard", "gecko", "iguana", "chameleon")},
    **{w: ("animal_species", "snake") for w in ("snake", "boa")},
    **{w: ("animal_species", "horse") for w in (
        "horse", "pony", "mare", "stallion", "foal", "colt", "filly", "mustang",
    )},
    "hedgehog": ("animal_species", "hedgehog"),
    "chinchilla": ("animal_species", "chinchilla"),
    **{w: ("animal_species", "frog") for w in ("frog", "toad")},
    **{w: ("animal_species", "duck") for w in ("duck", "duckling")},
    **{w: ("animal_species", "chicken") for w in ("chicken", "hen", "rooster")},
    "goat": ("animal_species", "goat"),
    **{w: ("animal_species", "pig") for w in ("pig", "piglet")},
    **{w: ("vehicle_type", "bicycle") for w in ("bicycle", "bike", "ebike", "tricycle")},
    **{w: ("vehicle_type", "car") for w in (
        "car", "sedan", "suv", "coupe", "hatchback", "minivan", "truck", "pickup", "van",
    )},
    **{w: ("vehicle_type", "motorcycle") for w in ("motorcycle", "motorbike", "moped")},
    **{w: ("vehicle_type", "boat") for w in ("boat", "kayak", "canoe", "sailboat", "yacht")},
    "scooter": ("vehicle_type", "scooter"),
    "brother": ("kinship", "brother"),
    "sister": ("kinship", "sister"),
    **{w: ("kinship", "father") for w in ("father", "dad")},
    **{w: ("kinship", "mother") for w in ("mother", "mom")},
    "husband": ("kinship", "husband"),
    "wife": ("kinship", "wife"),
    "son": ("kinship", "son"),
    "daughter": ("kinship", "daughter"),
    "uncle": ("kinship", "uncle"),
    "aunt": ("kinship", "aunt"),
    **{w: ("kinship", "grandfather") for w in ("grandfather", "grandpa")},
    **{w: ("kinship", "grandmother") for w in ("grandmother", "grandma")},
    "cousin": ("kinship", "cousin"),
    "nephew": ("kinship", "nephew"),
    "niece": ("kinship", "niece"),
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


_IRREGULAR_VERB_BASE: dict[str, str] = {
    "ran": "run",
    "won": "win",
    "bought": "buy",
    "took": "take", "taken": "take",
    "wrote": "write", "written": "write",
    "rode": "ride", "ridden": "ride",
    "drove": "drive", "driven": "drive",
    "flew": "fly", "flown": "fly",
    "swam": "swim", "swum": "swim",
    "ate": "eat", "eaten": "eat",
    "drank": "drink", "drunk": "drink",
    "sang": "sing", "sung": "sing",
    "spoke": "speak", "spoken": "speak",
    "broke": "break", "broken": "break",
    "chose": "choose", "chosen": "choose",
    "gave": "give", "given": "give",
    "built": "build",
    "spent": "spend",
    "sent": "send",
    "kept": "keep",
    "slept": "sleep",
    "met": "meet",
    "made": "make",
    "paid": "pay",
    "sold": "sell",
    "told": "tell",
    "taught": "teach",
    "caught": "catch",
    "brought": "bring",
    "thought": "think",
    "fought": "fight",
    "sought": "seek",
    "heard": "hear",
    "held": "hold",
    "lost": "lose",
    "began": "begin", "begun": "begin",
    "forgot": "forget", "forgotten": "forget",
    "wore": "wear", "worn": "wear",
    "fell": "fall", "fallen": "fall",
    "left": "leave",
}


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
        # Canonical evidence actor wins over client-supplied role aliases or
        # quoted transcript labels. AnswerEvidence preserves this field.
        speaker = str(get("actor") or get("speaker_role") or get("role") or get("speaker") or "").lower()
        if speaker and speaker != "user":
            continue
        stamp = _utc(get("created_at"))
        content = str(get("content") or "")
        parts = re.split(r"(?im)^\s*(user|assistant|system|tool)\s*:\s*", content)
        if len(parts) > 1:
            for i in range(1, len(parts), 2):
                if parts[i].lower() == "user":
                    entries.append((parts[i + 1], stamp))
        elif speaker == "user":
            entries.append((content, stamp))
    return entries


def _user_role_texts(rows: Sequence[Mapping[str, Any] | Any]) -> list[str]:
    """Keep speaker and subject attribution when reading legacy text evidence."""
    return [text for text, _stamp in _user_role_entries(rows)]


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
        mismatches: list[PremiseMismatch] = []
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

        # 1. Gather all fact records and evidence text
        distilled_facts, raw_trajectories, all_evidence_texts = self._normalize_inputs(
            facts=facts,
            evidence_rows=evidence_rows,
            trajectories=trajectories,
        )

        user_texts = _user_role_texts(evidence_rows or [])

        # 2. Check Role / Title presuppositions
        role_mismatch = self._check_role_title(
            query, distilled_facts, raw_trajectories, user_texts, at
        )
        if role_mismatch is not None:
            mismatches.append(role_mismatch)

        # 3. Check explicit quoted proper-entity presuppositions when evidence is provided
        quoted_mismatch = self._check_quoted_entity(query, all_evidence_texts)
        if quoted_mismatch is not None:
            mismatches.append(quoted_mismatch)

        # 4. Check location presuppositions
        loc_mismatch = self._check_location_conflict(query, user_texts)
        if loc_mismatch is not None:
            mismatches.append(loc_mismatch)

        # 5. Check entity / category presuppositions
        entity_mismatch = self._check_entity_conflict(query, user_texts)
        if entity_mismatch is not None:
            mismatches.append(entity_mismatch)

        # 6. Check unquoted multi-word capitalized title / entity presuppositions
        unquoted_mismatch = self._check_unquoted_entity(query, user_texts, all_evidence_texts)
        if unquoted_mismatch is not None:
            mismatches.append(unquoted_mismatch)

        # 7. Check temporal event anchor conflicts (including resolved relative expressions)
        temporal_mismatch = self._check_temporal_event_conflict(query, evidence_rows or [], at)
        if temporal_mismatch is not None:
            mismatches.append(temporal_mismatch)

        # 8. Check counterfactual comparative choices ("A or B" / "between A and B")
        cmp_mismatch = self._check_counterfactual_comparison(query, user_texts)
        if cmp_mismatch is not None:
            mismatches.append(cmp_mismatch)

        if not mismatches:
            return PremiseVerificationResult(
                is_consistent=True,
                abstention_recommended=False,
                mismatches=(),
                clean_abstention_text=None,
            )

        # Build clean direct abstention text from primary mismatch
        primary = mismatches[0]
        clean_text = primary.candidate_unanswerability_signal

        return PremiseVerificationResult(
            is_consistent=False,
            abstention_recommended=True,
            mismatches=tuple(mismatches),
            clean_abstention_text=clean_text,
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
                            is_current=bool(f.valid_to is None),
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

        for f in facts:
            if f.speaker_role.lower() != "user" or f.subject.lower() not in {"user", "self", "i"}:
                continue
            start, end = _utc(f.valid_from), _utc(f.valid_to)
            active = f.is_current if evaluated_at is None else (
                (start is None or start <= evaluated_at) and (end is None or evaluated_at < end)
            )
            if f.predicate.lower() in {"career_title", "job_title", "role", "position", "promoted_to"} and (active or past_tense) and f.value:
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
            tokens = m.group("span").split()
            at_sent_start = s_start == 0 or bool(re.search(r"[.!?;\n]\s*$", query[:s_start]))
            at_span_start = True
            while tokens:
                head_low = tokens[0].lower()
                is_num_weekday_night_title = (
                    head_low in _FULL_WEEKDAYS_OR_DEICTIC_LOWER
                    and len(tokens) >= 2
                    and tokens[1].lower() in _DAY_PARTS_LOWER
                    and (
                        len(tokens) == 2
                        or tokens[2].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                    )
                )
                if (
                    at_span_start
                    and s_start > 0
                    and head_low in (_WEEKDAYS_AND_UNITS_LOWER | _TEMPORAL_WORDS_LOWER)
                    and not is_num_weekday_night_title
                    and (
                        re.search(
                            r"\b(?:last|next|this|every|each|past|previous|following|coming)\s+\d+(?:\s+of)?\s+$",
                            query[:s_start],
                            re.IGNORECASE,
                        )
                        or _TEMPORAL_COMMA_PREFIX_BEFORE_RE.search(query[:s_start])
                    )
                ):
                    tokens.pop(0)
                    if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                        tokens.pop(0)
                    while (
                        len(tokens) >= 2
                        and tokens[0].lower() in {"and", "or"}
                        and tokens[1].lower()
                        in (_WEEKDAYS_AND_UNITS_LOWER | _TEMPORAL_WORDS_LOWER)
                        and not (
                            tokens[1].lower() in _FULL_WEEKDAYS_OR_DEICTIC_LOWER
                            and len(tokens) >= 4
                            and tokens[2].lower() in _DAY_PARTS_LOWER
                            and tokens[3].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                        )
                    ):
                        tokens.pop(0)
                        tokens.pop(0)
                        if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                            tokens.pop(0)
                    at_span_start = False
                    at_sent_start = False
                    continue
                if head_low in _SENTENCE_LEAD_CAP_SKIP or (
                    at_sent_start and head_low in _UNQUOTED_LEAD_VERB_SKIP
                ):
                    tokens.pop(0)
                    is_weekday_night_title = (
                        len(tokens) >= 2
                        and tokens[1].lower() in _DAY_PARTS_LOWER
                        and (
                            len(tokens) == 2
                            or tokens[2].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                        )
                    )
                    if (
                        head_low in _TEMPORAL_PREP_SKIP
                        and tokens
                        and tokens[0].lower() in _WEEKDAYS_AND_UNITS_LOWER
                        and not is_weekday_night_title
                    ):
                        tokens.pop(0)
                        if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                            tokens.pop(0)
                    at_span_start = False
                    at_sent_start = False
                    continue
                is_mod_weekday_night_title = (
                    len(tokens) >= 3
                    and tokens[1].lower() in _FULL_WEEKDAYS_OR_DEICTIC_LOWER
                    and tokens[2].lower() in _DAY_PARTS_LOWER
                    and (
                        len(tokens) == 3
                        or tokens[3].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                    )
                )
                if (
                    len(tokens) >= 2
                    and head_low in _TEMPORAL_MODIFIER_PREFIXES
                    and (
                        tokens[1].lower() in _WEEKDAYS_AND_UNITS_LOWER
                        or tokens[1].lower() in _TEMPORAL_WORDS_LOWER
                    )
                    and not is_mod_weekday_night_title
                ):
                    tokens.pop(0)
                    tokens.pop(0)
                    if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                        tokens.pop(0)
                    while (
                        len(tokens) >= 2
                        and tokens[0].lower() in {"and", "or"}
                        and tokens[1].lower() in (_WEEKDAYS_AND_UNITS_LOWER | _TEMPORAL_WORDS_LOWER)
                        and not (
                            tokens[1].lower() in _FULL_WEEKDAYS_OR_DEICTIC_LOWER
                            and len(tokens) >= 4
                            and tokens[2].lower() in _DAY_PARTS_LOWER
                            and tokens[3].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                        )
                    ):
                        tokens.pop(0)
                        tokens.pop(0)
                        if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                            tokens.pop(0)
                    at_span_start = False
                    at_sent_start = False
                    continue
                is_intervening_weekday_night_title = (
                    len(tokens) >= 4
                    and tokens[2].lower() in _FULL_WEEKDAYS_OR_DEICTIC_LOWER
                    and tokens[3].lower() in _DAY_PARTS_LOWER
                    and (
                        len(tokens) == 4
                        or tokens[4].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                    )
                )
                if (
                    len(tokens) >= 3
                    and head_low in _TEMPORAL_MODIFIER_PREFIXES
                    and (
                        tokens[1].lower() in _TEMPORAL_INTERVENING_MODS
                        or tokens[1].isdigit()
                    )
                    and (
                        tokens[2].lower() in _WEEKDAYS_AND_UNITS_LOWER
                        or tokens[2].lower() in _TEMPORAL_WORDS_LOWER
                    )
                    and not is_intervening_weekday_night_title
                ):
                    tokens.pop(0)
                    tokens.pop(0)
                    tokens.pop(0)
                    if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                        tokens.pop(0)
                    while (
                        len(tokens) >= 2
                        and tokens[0].lower() in {"and", "or"}
                        and tokens[1].lower()
                        in (_WEEKDAYS_AND_UNITS_LOWER | _TEMPORAL_WORDS_LOWER)
                        and not (
                            tokens[1].lower() in _FULL_WEEKDAYS_OR_DEICTIC_LOWER
                            and len(tokens) >= 4
                            and tokens[2].lower() in _DAY_PARTS_LOWER
                            and tokens[3].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                        )
                    ):
                        tokens.pop(0)
                        tokens.pop(0)
                        if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                            tokens.pop(0)
                    at_span_start = False
                    at_sent_start = False
                    continue
                is_of_weekday_night_title = (
                    len(tokens) >= 5
                    and tokens[3].lower() in _FULL_WEEKDAYS_OR_DEICTIC_LOWER
                    and tokens[4].lower() in _DAY_PARTS_LOWER
                    and (
                        len(tokens) == 5
                        or tokens[5].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                    )
                )
                if (
                    is_of_weekday_night_title
                    and len(tokens) >= 6
                    and head_low in _TEMPORAL_MODIFIER_PREFIXES
                    and (
                        tokens[1].lower() in _TEMPORAL_INTERVENING_MODS
                        or tokens[1].isdigit()
                    )
                    and tokens[2].lower() == "of"
                    and tokens[5].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                ):
                    tokens.pop(0)
                    tokens.pop(0)
                    tokens.pop(0)
                    at_span_start = False
                    at_sent_start = False
                    continue
                if (
                    len(tokens) >= 4
                    and head_low in _TEMPORAL_MODIFIER_PREFIXES
                    and (
                        tokens[1].lower() in _TEMPORAL_INTERVENING_MODS
                        or tokens[1].isdigit()
                    )
                    and tokens[2].lower() == "of"
                    and (
                        tokens[3].lower() in _WEEKDAYS_AND_UNITS_LOWER
                        or tokens[3].lower() in _TEMPORAL_WORDS_LOWER
                    )
                    and not is_of_weekday_night_title
                ):
                    tokens.pop(0)
                    tokens.pop(0)
                    tokens.pop(0)
                    tokens.pop(0)
                    if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                        tokens.pop(0)
                    while (
                        len(tokens) >= 2
                        and tokens[0].lower() in {"and", "or"}
                        and tokens[1].lower()
                        in (_WEEKDAYS_AND_UNITS_LOWER | _TEMPORAL_WORDS_LOWER)
                        and not (
                            tokens[1].lower() in _FULL_WEEKDAYS_OR_DEICTIC_LOWER
                            and len(tokens) >= 4
                            and tokens[2].lower() in _DAY_PARTS_LOWER
                            and tokens[3].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                        )
                    ):
                        tokens.pop(0)
                        tokens.pop(0)
                        if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                            tokens.pop(0)
                    at_span_start = False
                    at_sent_start = False
                    continue
                is_bare_weekday_daypart_title = (
                    len(tokens) >= 2
                    and tokens[1].lower() in _DAY_PARTS_LOWER
                    and (
                        len(tokens) == 2
                        or tokens[2].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                    )
                )
                if (
                    len(tokens) >= 2
                    and (
                        (
                            head_low in _FULL_WEEKDAYS_OR_DEICTIC_LOWER
                            and (
                                tokens[1].lower() in _DAY_PARTS_LOWER
                                or (
                                    at_sent_start
                                    and tokens[1].lower() not in _TITLE_CONNECTORS
                                )
                            )
                        )
                        or (
                            head_low in _ABBR_WEEKDAYS_LOWER
                            and tokens[1].lower() in _DAY_PARTS_LOWER
                        )
                    )
                    and not is_bare_weekday_daypart_title
                    and " ".join(t.lower() for t in tokens) not in combined_norm
                ):
                    tokens.pop(0)
                    if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                        tokens.pop(0)
                    while (
                        len(tokens) >= 2
                        and tokens[0].lower() in {"and", "or"}
                        and tokens[1].lower()
                        in (_FULL_WEEKDAYS_OR_DEICTIC_LOWER | _ABBR_WEEKDAYS_LOWER)
                    ):
                        if (
                            len(tokens) >= 3
                            and tokens[2].lower() in _DAY_PARTS_LOWER
                            and (
                                len(tokens) == 3
                                or tokens[3].lower() in _WEEKDAY_NIGHT_TITLE_FOLLOWS
                            )
                        ):
                            break
                        tokens.pop(0)
                        tokens.pop(0)
                        if tokens and tokens[0].lower() in _DAY_PARTS_LOWER:
                            tokens.pop(0)
                    at_span_start = False
                    at_sent_start = False
                    continue
                # Sentence-initial capitalisation is not evidence of a name ("Fix", "Migrate", "As").
                if at_sent_start and len(tokens) >= 2 and not any(
                    re.search(rf"\b{re.escape(tokens[0])}\b", text) for text in all_evidence_texts
                ):
                    tokens.pop(0)
                    at_span_start = False
                    at_sent_start = False
                    continue
                break
            while tokens and tokens[0].lower() in {"and", "or"}:
                tokens.pop(0)
            while tokens and tokens[-1].lower() in _TITLE_CONNECTORS:
                tokens.pop()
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
        evidence_rows: Sequence[Mapping[str, Any] | Any],
        evaluated_at: datetime | None,
    ) -> PremiseMismatch | None:
        q_dates = self._extract_explicit_dates(query)
        if len(q_dates) != 1:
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

        entries = _user_role_entries(evidence_rows)
        if not entries:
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
        if not user_texts:
            return None
        q_low = query.lower()
        if not any(re.search(rf"\b{re.escape(cue)}\b", q_low) for cue in _COMPARATIVE_CHOICE_CUES):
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
        pred_stems -= {_simple_stem(c) for c in _COMPARATIVE_CHOICE_CUES}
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

        entity_has_mention: dict[str, bool] = {}
        entity_has_pred: dict[str, bool] = {}
        for ent in entities:
            ent_sents = ent_sents_map[ent]
            entity_has_mention[ent] = bool(ent_sents)
            entity_has_pred[ent] = any(
                bool(_content_tokens(s) & pred_stems) and not _NEGATION_RE.search(s)
                for s in ent_sents
            )

        # Trigger when at least one entity has evidence mentioning it WITHOUT the shared predicate,
        # while at least one other entity grounds the predicate (or evidence mentions both entities).
        if any(entity_has_pred.values()):
            for ent in entities:
                if entity_has_mention[ent] and not entity_has_pred[ent]:
                    pred_desc = " ".join(sorted(pred_stems))
                    return PremiseMismatch(
                        mismatch_type="counterfactual_comparison",
                        query_premise=f"{ent} ({pred_desc})",
                        factual_grounding=f"{ent} lacks {pred_desc}",
                        confidence=0.88,
                        candidate_unanswerability_signal=(
                            f"The chat history does not establish that {ent} shares that comparison premise."
                        ),
                    )
        return None
